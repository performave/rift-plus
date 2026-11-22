use super::snapshot::PersistedLayout;
use super::*;

/// Crash-safe replacement of `path`. Returning success means the complete file reached the
/// filesystem, because SaveAndExit terminates the process immediately afterwards.
fn write_atomically(path: &Path, contents: &str) -> std::io::Result<()> {
    let parent = path.parent().filter(|parent| !parent.as_os_str().is_empty());
    if let Some(parent) = parent {
        fs::create_dir_all(parent)?;
    }
    let (temporary, mut file) = loop {
        let sequence = SAVE_TEMP_COUNTER.fetch_add(1, AtomicOrdering::Relaxed);
        let suffix = format!("{}.{sequence}.tmp", std::process::id());
        let temporary = path.with_extension(match path.extension() {
            Some(extension) => format!("{}.{suffix}", extension.to_string_lossy()),
            None => suffix,
        });
        match OpenOptions::new().write(true).create_new(true).mode(0o600).open(&temporary) {
            Ok(file) => break (temporary, file),
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error),
        }
    };
    let result = (|| {
        file.write_all(contents.as_bytes())?;
        file.sync_all()?;
        drop(file);
        // The rename is the commit point; syncing the directory makes it durable.
        fs::rename(&temporary, path)?;
        if let Some(parent) = parent {
            File::open(parent)?.sync_all()?;
        }
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(temporary);
    }
    result
}

impl LayoutEngine {
    /// Check that a layout file can be loaded, without building an engine from it.
    pub fn validate_file(path: PathBuf) -> anyhow::Result<()> {
        PersistedLayout::read(&path).map(|_| ())
    }

    /// How long ago the file at `path` was written, if that can be told.
    ///
    /// The file's mtime is the moment rift last saved, which with autosave running is the last
    /// moment it was known to be alive. The gap since then is how long the machine went without a
    /// window manager.
    pub fn snapshot_age(path: &Path) -> Option<Duration> {
        fs::metadata(path)
            .and_then(|meta| meta.modified())
            .ok()
            .and_then(|written| SystemTime::now().duration_since(written).ok())
    }

    /// Load the master snapshot used for process startup and report its persisted coverage.
    ///
    /// `max_age` bounds how stale the saved *windows* may be and still be put back; `None`
    /// accepts any age. A file past it still restores the desktops it describes, their workspaces
    /// and their layout modes, and lets every saved window go (PE-05).
    pub fn load_for_startup_restore(
        path: PathBuf,
        max_age: Option<Duration>,
    ) -> anyhow::Result<Self> {
        let age = Self::snapshot_age(&path);
        let stale = max_age.zip(age).is_some_and(|(max_age, age)| age > max_age);
        let snapshot = PersistedLayout::read(&path)?;
        let schema_version = snapshot.schema_version;
        let mut engine = snapshot.into_engine();
        engine.await_topology();
        if stale {
            tracing::info!(
                path = %path.display(),
                age_secs = age.map(|age| age.as_secs()),
                max_age_secs = max_age.map(|max_age| max_age.as_secs()),
                "Saved layout is older than the restore window; keeping the desktops' layouts and dropping the saved windows"
            );
        }
        // A record of a departure from that long ago would move desktops and windows the user
        // has long since arranged otherwise; like the saved windows, it is let go.
        if stale && engine.take_display_archive().is_some() {
            tracing::info!("Dropped the saved display archive with the stale windows");
        }
        let unavailable_windows = engine.discard_startup_candidates(
            stale,
            |window, id| {
                crate::sys::window_server::get_window(
                    crate::sys::window_server::WindowServerId::new(id),
                )
                .is_some_and(|info| info.pid == window.pid)
            },
            crate::sys::app::is_bundle_running,
        );
        tracing::info!(
            path = %path.display(),
            schema_version,
            native_spaces = engine.persistence.unresolved_spaces.len(),
            virtual_workspaces = engine.workspaces.workspaces.len(),
            restore_candidates = engine.persistence.pending.len(),
            unavailable_windows_ignored = unavailable_windows,
            "Loaded persisted layout for startup restore"
        );
        Ok(engine)
    }

    /// Let go of the saved windows a startup restore cannot use: every one, when the file is past
    /// the age window, and otherwise those with neither a live window nor a running app to match.
    ///
    /// Only where each window was goes stale. After a reboot or an afternoon away the windows have
    /// moved on, and putting them back where they were would fight the user, which is what the
    /// age window is for. Which layout a desktop is in, and what its workspaces are, is a setting
    /// the user chose, as true after a reboot as before one; dropping the whole file for the half
    /// that went stale is what brought a stacked desktop back as bsp. So a stale file's desktops
    /// come back empty, each in the layout it had, and whatever the user opens next tiles into it.
    pub(super) fn discard_startup_candidates(
        &mut self,
        stale: bool,
        window_server_identity_exists: impl FnMut(WindowId, u32) -> bool,
        application_identity_exists: impl FnMut(&str) -> bool,
    ) -> usize {
        if stale {
            let saved = self.persistence.pending.keys().copied().collect();
            return self.discard_saved_windows(saved);
        }
        self.discard_unmatchable_startup_candidates(
            window_server_identity_exists,
            application_identity_exists,
        )
    }

    /// Hold every saved destination until `resolve_saved_spaces` has proven it.
    pub(super) fn await_topology(&mut self) {
        self.persistence.awaiting_topology = true;
        self.persistence.unresolved_spaces =
            self.workspaces.workspaces.values().map(|workspace| workspace.space).collect();
    }

    pub(crate) fn deserialize_from_str(buf: &str) -> anyhow::Result<Self> {
        Ok(PersistedLayout::parse(buf)?.into_engine())
    }

    /// Read a running engine's snapshot, as the second line of a trace carries one. The fork's
    /// reader had to heal these, giving each desktop never laid out the placeholder state its
    /// first exposure would; the merged format needs nothing of the kind, since a workspace with
    /// no tree yet is valid there, so this is the file reader under the name the replay uses.
    pub(crate) fn deserialize_snapshot_from_str(buf: &str) -> anyhow::Result<Self> {
        Self::deserialize_from_str(buf)
    }

    /// Capture and atomically save one coherent snapshot, leaving the engine untouched. A file
    /// that would not load is never committed.
    pub fn save_current_layout(
        &self,
        path: PathBuf,
        window_store: &WindowStore,
        active_space: Option<SpaceId>,
    ) -> std::io::Result<()> {
        // Until the topology is known, a live window can sit in a different workspace from its own
        // pending slot, so this state has no one coherent snapshot.
        if self.persistence.awaiting_topology && !self.persistence.pending.is_empty() {
            return Err(std::io::Error::other(
                "saved layout is still waiting for displays",
            ));
        }
        let serialized = self.snapshot_string(window_store, active_space);
        PersistedLayout::parse(&serialized).map_err(|error| {
            std::io::Error::new(std::io::ErrorKind::InvalidData, error.to_string())
        })?;
        write_atomically(&path, &serialized)
    }

    pub fn serialize_to_string(&self, window_store: &WindowStore) -> String {
        self.snapshot_string(window_store, None)
    }

    /// The snapshot a save writes, kept in memory instead of on disk: what the display record
    /// holds of the desktops a departing display took with it, to restore them from when it
    /// returns (docs/upstream-sync-plan.md, (b)). `snapshot_string` observes the engine without
    /// touching it, so the fork's "light" variant, which existed to avoid a save's rewrites, is
    /// the same call now.
    pub fn snapshot_current_layout(&self, window_store: &WindowStore) -> String {
        self.snapshot_string_with(window_store, None, None)
    }

    pub fn finish_loading(
        &mut self,
        virtual_workspace_config: &VirtualWorkspaceSettings,
        layout_settings: &LayoutSettings,
    ) -> Result<(), String> {
        let plan = self.workspaces.plan_settings_names(virtual_workspace_config, true)?;
        self.apply_layout_settings(layout_settings);
        self.app_rules = AppRuleEngine::new(&virtual_workspace_config.app_rules);
        self.workspaces.apply_settings(virtual_workspace_config, layout_settings, plan);
        Ok(())
    }
}

impl PersistedLayout {
    pub(super) fn read(path: &Path) -> anyhow::Result<Self> {
        let mut buf = String::new();
        File::open(path)?.read_to_string(&mut buf)?;
        Self::parse(&buf)
    }
}
