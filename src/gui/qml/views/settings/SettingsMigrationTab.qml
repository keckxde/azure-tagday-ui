import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import "../../components"

ColumnLayout {
    id: migrationTabRoot
    Layout.fillWidth: true
    spacing: 16

    property var submoduleAuditEntries: []
    property var migrationStatusEntries: []
    property string repoFilterQuery: ""
    property string repoStatusFilter: "all" // "all", "ok", "failed", "pending"
    property string forgejoConnStatusText: ""
    property bool forgejoConnSuccess: false
    property bool showForgejoToken: false
    property var worktreeScanResult: null
    property var modifiedWorktreesByName: ({})

    readonly property var filteredMigrationStatusEntries: {
        var list = migrationStatusEntries || [];
        var q = (repoFilterQuery || "").trim().toLowerCase();
        var sf = repoStatusFilter || "all";
        var out = [];
        for (var i = 0; i < list.length; i++) {
            var item = list[i];
            if (!item) continue;
            var st = (item.local_status || "PENDING").toUpperCase();
            if (sf === "ok" && st !== "OK") continue;
            if (sf === "failed" && st !== "FAILED" && st !== "SUBMODULE_WARN") continue;
            if (sf === "pending" && st !== "PENDING") continue;
            if (q !== "") {
                var rName = String(item.repo_name || "").toLowerCase();
                var rErr = String(item.last_error || "").toLowerCase();
                if (rName.indexOf(q) === -1 && rErr.indexOf(q) === -1) continue;
            }
            out.push(item);
        }
        return out;
    }

    function syncMigrationInputsFromBackend() {
        if (!backend) return;
        var targetDir = backend.backupTargetDir || "";
        if (worktreeScanResult && worktreeScanResult.target_dir) {
            var normScan = String(worktreeScanResult.target_dir || "").replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();
            var normTarget = String(targetDir).replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();
            if (normTarget !== "" && normScan !== normTarget) {
                worktreeScanResult = null;
                modifiedWorktreesByName = ({});
            }
        }
        if (!backupDirInput.activeFocus) {
            if (backupDirInput.text !== targetDir) {
                backupDirInput.text = targetDir;
            }
        }
        if (!forgejoUrlInput.activeFocus) {
            var fgUrl = backend.forgejoUrl || "";
            if (forgejoUrlInput.text !== fgUrl) {
                forgejoUrlInput.text = fgUrl;
            }
        }
        if (!forgejoOrgInput.activeFocus) {
            var fgOrg = backend.forgejoOrg || "";
            if (forgejoOrgInput.text !== fgOrg) {
                forgejoOrgInput.text = fgOrg;
            }
        }
        if (!forgejoTokenInput.activeFocus) {
            var fgToken = backend.forgejoToken || "";
            if (forgejoTokenInput.text !== fgToken) {
                forgejoTokenInput.text = fgToken;
            }
        }
    }

    function refreshMigrationModels() {
        if (!backend) return;
        submoduleAuditEntries = backend.getSubmoduleAuditList() || [];
        migrationStatusEntries = backend.getMigrationStatusList() || [];
        syncMigrationInputsFromBackend();
    }

    Component.onCompleted: {
        Qt.callLater(refreshMigrationModels);
    }

    Connections {
        target: backend

        function onSettingsChanged() {
            migrationTabRoot.refreshMigrationModels();
        }

        function onMigrationSettingsChanged() {
            migrationTabRoot.refreshMigrationModels();
        }

        function onRepositoriesChanged() {
            migrationTabRoot.refreshMigrationModels();
        }

        function onProgressChanged() {
            if (backend && backend.isBusy) {
                migrationTabRoot.refreshMigrationModels();
            }
        }

        function onSubmoduleAuditCompleted(report) {
            migrationTabRoot.refreshMigrationModels();
            if (report) {
                var needsFix = report.needs_conversion_count || 0;
                var totalSubs = report.total_submodules || 0;
                if (needsFix > 0) {
                    root.bannerMsg = "⚠️ Submodule Audit: Found " + needsFix + " non-relative TFS URL(s) across " + (report.repos_needing_conversion || 0) + " repository/repositories.";
                    root.bannerType = "info";
                } else {
                    root.bannerMsg = "✅ Submodule Audit: All " + totalSubs + " submodule URL(s) are already using clean relative paths!";
                    root.bannerType = "success";
                }
            }
        }

        function onSubmoduleConversionCompleted(res) {
            migrationTabRoot.refreshMigrationModels();
            if (res) {
                var updCount = (res.updated_repos || []).length;
                var failCount = (res.failed_repos || []).length;
                if (failCount === 0) {
                    root.bannerMsg = "✅ Converted .gitmodules to relative paths in " + updCount + " repository/repositories.";
                    root.bannerType = "success";
                } else {
                    root.bannerMsg = "⚠️ Updated " + updCount + " repo(s), failed on " + failCount + " repo(s). Check Sync Logs for details.";
                    root.bannerType = "error";
                }
            }
        }

        function onRepositoryBackupCompleted(manifest) {
            migrationTabRoot.refreshMigrationModels();
            if (manifest) {
                var ok = manifest.ok_count || 0;
                var fail = manifest.failed_count || 0;
                var warn = manifest.submodule_warning_count || 0;
                var singleRepo = manifest.single_repo || "";
                if (singleRepo !== "") {
                    if (fail === 0 && warn === 0) {
                        root.bannerMsg = "✅ Repository '" + singleRepo + "' (" + (manifest.backup_mode || "both") + ") erfolgreich synchronisiert!";
                        root.bannerType = "success";
                    } else if (warn > 0 && fail === 0) {
                        root.bannerMsg = "⚠️ Repository '" + singleRepo + "' synchronisiert (mit Submodule-Hinweis).";
                        root.bannerType = "info";
                    } else {
                        root.bannerMsg = "❌ Backup für '" + singleRepo + "' fehlgeschlagen. Details in der Statusliste.";
                        root.bannerType = "error";
                    }
                } else if (fail === 0) {
                    root.bannerMsg = "✅ Local Backup (" + (manifest.backup_mode || "both") + ") complete: " + ok + " repositories verified at " + (manifest.target_dir || "");
                    root.bannerType = "success";
                } else {
                    root.bannerMsg = "⚠️ Local Backup finished with " + fail + " error(s) and " + ok + " succeeded.";
                    root.bannerType = "error";
                }
            }
        }

        function onForgejoSyncCompleted(res) {
            migrationTabRoot.refreshMigrationModels();
            if (res) {
                var ok = res.ok_count || 0;
                var fail = res.failed_count || 0;
                var singleRepo = res.single_repo || "";
                if (singleRepo !== "") {
                    if (fail === 0) {
                        root.bannerMsg = "✅ Repository '" + singleRepo + "' erfolgreich nach Forgejo ('" + (res.org_name || "") + "') synchronisiert!";
                        root.bannerType = "success";
                    } else {
                        root.bannerMsg = "❌ Forgejo-Sync für '" + singleRepo + "' fehlgeschlagen.";
                        root.bannerType = "error";
                    }
                } else if (fail === 0) {
                    root.bannerMsg = "✅ Forgejo Standby Sync complete: " + ok + " repositories synced to Organization '" + (res.org_name || "") + "'.";
                    root.bannerType = "success";
                } else {
                    root.bannerMsg = "⚠️ Forgejo Sync finished with " + fail + " error(s) and " + ok + " succeeded.";
                    root.bannerType = "error";
                }
            }
        }

        function onWorktreeScanCompleted(res) {
            migrationTabRoot.worktreeScanResult = res || null;
            var map = {};
            if (res && res.modified_repositories) {
                for (var i = 0; i < res.modified_repositories.length; i++) {
                    var entry = res.modified_repositories[i];
                    if (entry && entry.repo_name) {
                        map[entry.repo_name] = entry;
                    }
                }
            }
            migrationTabRoot.modifiedWorktreesByName = map;
            if (res) {
                var modCount = res.modified_count || 0;
                var totalScanned = res.total_scanned || 0;
                if (modCount > 0) {
                    root.bannerMsg = "⚠️ " + modCount + " modified worktree repository/repositories detected (" + totalScanned + " scanned) — open in VSCode or Explorer to review, commit & push manually.";
                    root.bannerType = "info";
                } else {
                    root.bannerMsg = "✅ All " + totalScanned + " worktree repositories are clean — no uncommitted changes or unpushed commits.";
                    root.bannerType = "success";
                }
            }
        }
    }

    // =========================================================================
    // 1. MILESTONE 1: Submodule (.gitmodules) URL Auditor & Relative Converter
    // =========================================================================
    Rectangle {
        Layout.fillWidth: true
        implicitHeight: subAuditCol.implicitHeight + 36
        color: "#161b22"
        radius: 8
        border.color: "#30363d"
        border.width: 1

        ColumnLayout {
            id: subAuditCol
            anchors.fill: parent
            anchors.margins: 18
            spacing: 12

            RowLayout {
                Layout.fillWidth: true
                spacing: 10

                Text { text: "🔍"; font.pixelSize: 20 }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 2
                    Text {
                        text: "Submodule URL Check & Relative-Path Conversion (.gitmodules)"
                        font.family: "Segoe UI, sans-serif"
                        font.pixelSize: 15
                        font.weight: Font.Bold
                        color: "#f0f6fc"
                    }
                    Text {
                        text: "Audits .gitmodules across all repositories to detect hardcoded absolute TFS URLs and convert them to portable relative paths (../RepoName) before local cloning or Forgejo migration."
                        font.family: "Segoe UI, sans-serif"
                        font.pixelSize: 11
                        color: "#8b949e"
                        wrapMode: Text.WordWrap
                        Layout.fillWidth: true
                    }
                }

                Button {
                    text: "🔍 Check Submodules"
                    enabled: backend ? !backend.isBusy : false
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    contentItem: Text {
                        text: parent.text; font: parent.font; color: "#ffffff"
                        horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        implicitHeight: 34; implicitWidth: 165; radius: 6
                        color: parent.hovered ? "#388bfd" : "#1f6feb"
                        border.color: "#58a6ff"; border.width: 1
                    }
                    onClicked: {
                        if (backend) backend.checkSubmodulesAsync("");
                    }
                }

                Button {
                    text: "🛠️ Convert All to Relative"
                    enabled: backend ? (!backend.isBusy && migrationTabRoot.submoduleAuditEntries.length > 0) : false
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    contentItem: Text {
                        text: parent.text; font: parent.font; color: "#ffffff"
                        horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        implicitHeight: 34; implicitWidth: 185; radius: 6
                        color: parent.hovered ? "#2ea043" : "#238636"
                        border.color: "#3fb950"; border.width: 1
                    }
                    onClicked: {
                        if (backend) backend.convertSubmodulesToRelativeAsync([], "", false);
                    }
                }
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: "#21262d" }

            // Submodule Audit Entries List
            Text {
                visible: migrationTabRoot.submoduleAuditEntries.length === 0
                text: "No cached submodule audit entries yet. Click '🔍 Check Submodules' to scan all project repositories."
                font.family: "Segoe UI, sans-serif"
                font.pixelSize: 11
                color: "#8b949e"
            }

            ColumnLayout {
                Layout.fillWidth: true
                spacing: 6
                visible: migrationTabRoot.submoduleAuditEntries.length > 0

                Repeater {
                    model: migrationTabRoot.submoduleAuditEntries

                    Rectangle {
                        Layout.fillWidth: true
                        implicitHeight: 36
                        radius: 6
                        color: "#0d1117"
                        border.color: modelData.classification === "RELATIVE_OK" ? "#238636" : "#d29922"
                        border.width: 1

                        RowLayout {
                            anchors.fill: parent
                            anchors.leftMargin: 12
                            anchors.rightMargin: 12
                            spacing: 10

                            Text {
                                text: modelData.classification === "RELATIVE_OK" ? "✓" : "⚠️"
                                font.pixelSize: 12
                                color: modelData.classification === "RELATIVE_OK" ? "#3fb950" : "#f0883e"
                            }

                            Text {
                                text: (modelData.parent_repo_name || "") + " ➔ " + (modelData.submodule_path || "")
                                font.family: "Segoe UI, sans-serif"
                                font.pixelSize: 12
                                font.weight: Font.DemiBold
                                color: "#f0f6fc"
                            }

                            Text {
                                text: modelData.current_url || ""
                                font.family: "Consolas, monospace"
                                font.pixelSize: 11
                                color: "#8b949e"
                                elide: Text.ElideMiddle
                                Layout.fillWidth: true
                            }

                            Text {
                                visible: modelData.classification !== "RELATIVE_OK" && !!modelData.proposed_relative_url
                                text: "➔ " + (modelData.proposed_relative_url || "")
                                font.family: "Consolas, monospace"
                                font.pixelSize: 11
                                font.weight: Font.Bold
                                color: "#58a6ff"
                            }

                            Rectangle {
                                implicitHeight: 20
                                implicitWidth: clsTxt.implicitWidth + 12
                                radius: 10
                                color: modelData.classification === "RELATIVE_OK" ? "#162b20" : "#3d2800"
                                border.color: modelData.classification === "RELATIVE_OK" ? "#238636" : "#d29922"
                                border.width: 1

                                Text {
                                    id: clsTxt
                                    anchors.centerIn: parent
                                    text: modelData.classification || ""
                                    font.pixelSize: 9
                                    font.weight: Font.Bold
                                    color: modelData.classification === "RELATIVE_OK" ? "#3fb950" : "#f0883e"
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    // =========================================================================
    // 2. PATH 1: Local Repository Backup (Worktree / Bare Mirror / Both Toggle)
    // =========================================================================
    Rectangle {
        Layout.fillWidth: true
        implicitHeight: path1Col.implicitHeight + 36
        color: "#161b22"
        radius: 8
        border.color: "#30363d"
        border.width: 1

        ColumnLayout {
            id: path1Col
            anchors.fill: parent
            anchors.margins: 18
            spacing: 14

            RowLayout {
                Layout.fillWidth: true
                spacing: 10

                Text { text: "💾"; font.pixelSize: 20 }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 2
                    Text {
                        text: "Path 1: Local Repository Backup (Recursive Clones & Bare Mirrors)"
                        font.family: "Segoe UI, sans-serif"
                        font.pixelSize: 15
                        font.weight: Font.Bold
                        color: "#f0f6fc"
                    }
                    Text {
                        text: "Clones and incrementally updates all repositories in topological order (submodules first) with a SQLite database snapshot and backup_manifest.json."
                        font.family: "Segoe UI, sans-serif"
                        font.pixelSize: 11
                        color: "#8b949e"
                        wrapMode: Text.WordWrap
                        Layout.fillWidth: true
                    }
                }
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: "#21262d" }

            // Target Directory Input + Browse
            RowLayout {
                Layout.fillWidth: true
                spacing: 10

                Text {
                    text: "Target Folder:"
                    font.family: "Segoe UI, sans-serif"
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    color: "#c9d1d9"
                }

                TextField {
                    id: backupDirInput
                    Layout.fillWidth: true
                    implicitHeight: 34
                    font.family: "Consolas, monospace"
                    font.pixelSize: 12
                    text: backend ? backend.backupTargetDir : ""
                    placeholderText: "e.g. D:/TFS_Backup"
                    placeholderTextColor: "#484f58"
                    color: "#f0f6fc"
                    background: Rectangle {
                        color: "#0d1117"; radius: 6
                        border.color: backupDirInput.activeFocus ? "#58a6ff" : "#30363d"; border.width: 1
                    }
                    onEditingFinished: {
                        if (backend) backend.backupTargetDir = backupDirInput.text;
                    }
                }

                Button {
                    text: "📁 Browse..."
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    contentItem: Text {
                        text: parent.text; font: parent.font; color: "#f0f6fc"
                        horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        implicitHeight: 34; implicitWidth: 105; radius: 6
                        color: parent.hovered ? "#30363d" : "#21262d"
                        border.color: parent.hovered ? "#58a6ff" : "#30363d"; border.width: 1
                    }
                    onClicked: {
                        if (backend) {
                            var chosen = backend.browse_backup_dir();
                            if (chosen) backupDirInput.text = chosen;
                        }
                    }
                }

                Button {
                    text: "🛡️ Trust Safe Dir"
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    ToolTip.visible: hovered
                    ToolTip.text: "Bereitet 'git config --global --add safe.directory' für das gewählte Backup-Verzeichnis, alle Mirrors/Worktrees und UNC-Netzwerkpfade vor (wird auch automatisch beim Backup ausgeführt)."
                    contentItem: Text {
                        text: parent.text; font: parent.font; color: "#58a6ff"
                        horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        implicitHeight: 34; implicitWidth: 135; radius: 6
                        color: parent.hovered ? "#1f324d" : "#16243b"
                        border.color: "#388bfd"; border.width: 1
                    }
                    onClicked: {
                        if (backend) {
                            backend.backupTargetDir = backupDirInput.text;
                            var added = backend.configureGitSafeDirectory(backupDirInput.text);
                            root.bannerMsg = "🛡️ Global Git safe.directory konfiguriert für '" + backupDirInput.text + "' (" + (added ? added.length : 0) + " neue Einträge hinzugefügt, inkl. Mirrors & UNC-Freigaben).";
                            root.bannerType = "success";
                        }
                    }
                }
            }

            // Backup Format Toggle (Worktree | Bare Mirror | Both) + Run Actions
            RowLayout {
                Layout.fillWidth: true
                spacing: 10

                Text {
                    text: "Backup Format:"
                    font.family: "Segoe UI, sans-serif"
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    color: "#c9d1d9"
                }

                Repeater {
                    model: [
                        { id: "worktree", label: "📁 Worktree (--recurse-submodules)" },
                        { id: "mirror",   label: "🪞 Bare Mirror (--mirror)" },
                        { id: "both",     label: "⚡ Both (Mirror + Worktree)" }
                    ]

                    Rectangle {
                        property bool isCurrentMode: (backend ? backend.backupMode : "both") === modelData.id
                        implicitHeight: 32
                        implicitWidth: modeLabel.implicitWidth + 24
                        radius: 6
                        color: isCurrentMode ? "#16243b" : "#0d1117"
                        border.color: isCurrentMode ? "#58a6ff" : "#30363d"
                        border.width: 1

                        Text {
                            id: modeLabel
                            anchors.centerIn: parent
                            text: modelData.label
                            font.family: "Segoe UI, sans-serif"
                            font.pixelSize: 11
                            font.weight: parent.isCurrentMode ? Font.Bold : Font.Normal
                            color: parent.isCurrentMode ? "#58a6ff" : "#8b949e"
                        }

                        MouseArea {
                            anchors.fill: parent
                            cursorShape: Qt.PointingHandCursor
                            onClicked: {
                                if (backend) backend.backupMode = modelData.id;
                            }
                        }
                    }
                }

                Item { Layout.fillWidth: true }

                Button {
                    text: "🔄 Run Standby Backup"
                    enabled: backend ? !backend.isBusy : false
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    contentItem: Text {
                        text: parent.text; font: parent.font; color: "#ffffff"
                        horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        implicitHeight: 34; implicitWidth: 165; radius: 6
                        color: parent.hovered ? "#2ea043" : "#238636"
                        border.color: "#3fb950"; border.width: 1
                    }
                    onClicked: {
                        if (backend) {
                            backend.backupTargetDir = backupDirInput.text;
                            backend.backupRepositoriesAsync(backupDirInput.text, backend.backupMode, false);
                        }
                    }
                }

                Button {
                    text: "🔁 Retry Failed / Pending"
                    enabled: backend ? !backend.isBusy : false
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    contentItem: Text {
                        text: parent.text; font: parent.font; color: "#f0883e"
                        horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        implicitHeight: 34; implicitWidth: 175; radius: 6
                        color: parent.hovered ? "#3d2800" : "#261b08"
                        border.color: "#d29922"; border.width: 1
                    }
                    onClicked: {
                        if (backend) {
                            backend.backupTargetDir = backupDirInput.text;
                            backend.retryFailedBackupsAsync(true);
                        }
                    }
                }

                Button {
                    text: "⚡ Force Full Update"
                    enabled: backend ? !backend.isBusy : false
                    font.pixelSize: 12
                    contentItem: Text {
                        text: parent.text; font: parent.font; color: "#c9d1d9"
                        horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        implicitHeight: 34; implicitWidth: 145; radius: 6
                        color: parent.hovered ? "#30363d" : "#21262d"
                        border.color: "#30363d"; border.width: 1
                    }
                    onClicked: {
                        if (backend) {
                            backend.backupTargetDir = backupDirInput.text;
                            backend.backupRepositoriesAsync(backupDirInput.text, backend.backupMode, true);
                        }
                    }
                }
            }

            // Git Step Timeout Configuration for Huge Repositories / Slow Network Drives
            RowLayout {
                Layout.fillWidth: true
                spacing: 10

                Text {
                    text: "⏱️ Git Timeout (pro Schritt):"
                    font.family: "Segoe UI, sans-serif"
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    color: "#c9d1d9"
                }

                Repeater {
                    model: [
                        { minutes: 10,  label: "10 Min" },
                        { minutes: 30,  label: "30 Min" },
                        { minutes: 60,  label: "60 Min (1h)" },
                        { minutes: 120, label: "120 Min (2h)" },
                        { minutes: 0,   label: "∞ Kein Timeout (Unbegrenzt)" }
                    ]

                    Rectangle {
                        property bool isCurrentTimeout: (backend ? backend.backupGitTimeoutMinutes : 60) === modelData.minutes
                        implicitHeight: 28
                        implicitWidth: toLabel.implicitWidth + 20
                        radius: 6
                        color: isCurrentTimeout ? "#16243b" : "#0d1117"
                        border.color: isCurrentTimeout ? "#58a6ff" : "#30363d"
                        border.width: 1

                        Text {
                            id: toLabel
                            anchors.centerIn: parent
                            text: modelData.label
                            font.family: "Segoe UI, sans-serif"
                            font.pixelSize: 11
                            font.weight: parent.isCurrentTimeout ? Font.Bold : Font.Normal
                            color: parent.isCurrentTimeout ? "#58a6ff" : "#8b949e"
                        }

                        MouseArea {
                            anchors.fill: parent
                            cursorShape: Qt.PointingHandCursor
                            onClicked: {
                                if (backend) backend.setBackupGitTimeoutMinutes(modelData.minutes);
                            }
                        }
                    }
                }

                Item { Layout.fillWidth: true }

                Text {
                    text: "💡 Verlängert sich automatisch bei aktiver Disk-/Netzwerk-I/O & setzt unterbrochene Clones fort."
                    font.family: "Segoe UI, sans-serif"
                    font.pixelSize: 10
                    color: "#8b949e"
                    elide: Text.ElideRight
                }
            }

            // Worktree Modification Check Row (read-only scan; suggests opening VSCode/Explorer)
            RowLayout {
                Layout.fillWidth: true
                spacing: 10

                Button {
                    text: (backend && backend.isScanningWorktrees) ? "⏳ Scanning..." : "🔍 Check Modified Worktrees"
                    enabled: backend ? !backend.isScanningWorktrees : false
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    ToolTip.visible: hovered
                    ToolTip.text: "Scannt alle lokalen Worktrees unter <Target Folder>/worktrees auf uncommittete Änderungen oder ungesendete Commits (ohne automatischen Push)."
                    contentItem: Text {
                        text: parent.text; font: parent.font
                        color: parent.enabled ? "#f0883e" : "#8b949e"
                        horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        implicitHeight: 34; implicitWidth: 215; radius: 6
                        color: parent.hovered && parent.enabled ? "#3d2800" : "#261b08"
                        border.color: parent.enabled ? "#d29922" : "#30363d"; border.width: 1
                    }
                    onClicked: {
                        if (backend) {
                            backend.backupTargetDir = backupDirInput.text;
                            backend.scanWorktreeModificationsAsync(backupDirInput.text);
                        }
                    }
                }

                Text {
                    text: "Prüft lokale Worktree-Klone auf uncommittete Änderungen oder unpushed Commits — Push erfolgt bewusst manuell über VSCode oder Explorer."
                    font.family: "Segoe UI, sans-serif"
                    font.pixelSize: 11
                    color: "#8b949e"
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                }
            }
        }
    }

    // =========================================================================
    // 2b. WORKTREE MODIFICATION SCAN RESULTS CARD
    // =========================================================================
    Rectangle {
        Layout.fillWidth: true
        visible: migrationTabRoot.worktreeScanResult !== null
        implicitHeight: worktreeScanCol.implicitHeight + 32
        color: (migrationTabRoot.worktreeScanResult && (migrationTabRoot.worktreeScanResult.modified_count || 0) > 0) ? "#1f1912" : "#122117"
        radius: 8
        border.color: (migrationTabRoot.worktreeScanResult && (migrationTabRoot.worktreeScanResult.modified_count || 0) > 0) ? "#d29922" : "#238636"
        border.width: 1

        ColumnLayout {
            id: worktreeScanCol
            anchors.fill: parent
            anchors.margins: 16
            spacing: 10

            // Clean banner when modified_count === 0
            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                visible: migrationTabRoot.worktreeScanResult !== null && (migrationTabRoot.worktreeScanResult.modified_count || 0) === 0

                Text {
                    text: "✅ All " + (migrationTabRoot.worktreeScanResult ? (migrationTabRoot.worktreeScanResult.total_scanned || 0) : 0) + " worktree repositories are clean — no uncommitted changes or unpushed commits."
                    font.family: "Segoe UI, sans-serif"
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    color: "#3fb950"
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                }
            }

            // Modified repositories warning header + list when modified_count > 0
            ColumnLayout {
                Layout.fillWidth: true
                spacing: 10
                visible: migrationTabRoot.worktreeScanResult !== null && (migrationTabRoot.worktreeScanResult.modified_count || 0) > 0

                RowLayout {
                    Layout.fillWidth: true
                    spacing: 8

                    Text {
                        text: "⚠️ " + (migrationTabRoot.worktreeScanResult ? (migrationTabRoot.worktreeScanResult.modified_count || 0) : 0) + " modified worktree repository/repositories detected — open in VSCode or Explorer to review, commit & push manually"
                        font.family: "Segoe UI, sans-serif"
                        font.pixelSize: 13
                        font.weight: Font.Bold
                        color: "#f0883e"
                        wrapMode: Text.WordWrap
                        Layout.fillWidth: true
                    }
                }

                Repeater {
                    model: migrationTabRoot.worktreeScanResult ? (migrationTabRoot.worktreeScanResult.modified_repositories || []) : []

                    Rectangle {
                        Layout.fillWidth: true
                        implicitHeight: modRepoRow.implicitHeight + 16
                        radius: 6
                        color: "#0d1117"
                        border.color: "#5a3e1b"
                        border.width: 1

                        RowLayout {
                            id: modRepoRow
                            anchors.fill: parent
                            anchors.margins: 8
                            anchors.leftMargin: 12
                            anchors.rightMargin: 12
                            spacing: 10

                            Text {
                                text: modelData.repo_name || ""
                                font.family: "Segoe UI, sans-serif"
                                font.pixelSize: 12
                                font.weight: Font.Bold
                                color: "#f0f6fc"
                                Layout.preferredWidth: 180
                                elide: Text.ElideRight
                            }

                            Rectangle {
                                visible: !!(modelData.branch && modelData.branch !== "")
                                implicitHeight: 20
                                implicitWidth: wtBranchTxt.implicitWidth + 12
                                radius: 10
                                color: "#16243b"
                                border.color: "#388bfd"
                                border.width: 1
                                Text {
                                    id: wtBranchTxt
                                    anchors.centerIn: parent
                                    text: modelData.branch || ""
                                    font.family: "Consolas, monospace"
                                    font.pixelSize: 10
                                    font.weight: Font.Bold
                                    color: "#58a6ff"
                                }
                            }

                            Rectangle {
                                visible: !!modelData.has_uncommitted_changes
                                implicitHeight: 20
                                implicitWidth: wtChangedTxt.implicitWidth + 12
                                radius: 10
                                color: "#3d2800"
                                border.color: "#d29922"
                                border.width: 1
                                Text {
                                    id: wtChangedTxt
                                    anchors.centerIn: parent
                                    text: "✏️ " + (modelData.changed_files_count || 0) + " changed"
                                    font.pixelSize: 10
                                    font.weight: Font.Bold
                                    color: "#f0883e"
                                }
                            }

                            Rectangle {
                                visible: !!modelData.has_unpushed_commits
                                implicitHeight: 20
                                implicitWidth: wtAheadTxt.implicitWidth + 12
                                radius: 10
                                color: "#2b1d3d"
                                border.color: "#a371f7"
                                border.width: 1
                                Text {
                                    id: wtAheadTxt
                                    anchors.centerIn: parent
                                    text: "⬆️ " + (modelData.ahead_count || 0) + " unpushed"
                                    font.pixelSize: 10
                                    font.weight: Font.Bold
                                    color: "#d2a8ff"
                                }
                            }

                            Item {
                                Layout.fillWidth: true
                                implicitHeight: wtHintTxt.implicitHeight

                                Text {
                                    id: wtHintTxt
                                    anchors.fill: parent
                                    text: modelData.hint || ""
                                    font.family: "Segoe UI, sans-serif"
                                    font.pixelSize: 11
                                    color: "#c9d1d9"
                                    elide: Text.ElideRight
                                    verticalAlignment: Text.AlignVCenter
                                }

                                MouseArea {
                                    id: wtHintMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    ToolTip.visible: containsMouse && !!(modelData.changed_files_preview && modelData.changed_files_preview.length > 0)
                                    ToolTip.text: (modelData.changed_files_preview || []).join("\n")
                                }
                            }

                            Button {
                                text: "💻 VSCode"
                                font.pixelSize: 11
                                font.weight: Font.DemiBold
                                ToolTip.visible: hovered
                                ToolTip.text: "Worktree in Visual Studio Code öffnen: " + (modelData.worktree_path || "")
                                contentItem: Text {
                                    text: parent.text; font: parent.font; color: "#58a6ff"
                                    horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                                }
                                background: Rectangle {
                                    implicitHeight: 26; implicitWidth: 84; radius: 5
                                    color: parent.hovered ? "#1f324d" : "#16243b"
                                    border.color: "#388bfd"; border.width: 1
                                }
                                onClicked: {
                                    if (backend && modelData.worktree_path) {
                                        backend.open_path_in_vscode(modelData.worktree_path);
                                    }
                                }
                            }

                            Button {
                                text: "📂 Explorer"
                                font.pixelSize: 11
                                font.weight: Font.DemiBold
                                ToolTip.visible: hovered
                                ToolTip.text: "Worktree-Ordner im Explorer öffnen: " + (modelData.worktree_path || "")
                                contentItem: Text {
                                    text: parent.text; font: parent.font; color: "#c9d1d9"
                                    horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                                }
                                background: Rectangle {
                                    implicitHeight: 26; implicitWidth: 88; radius: 5
                                    color: parent.hovered ? "#30363d" : "#161b22"
                                    border.color: "#30363d"; border.width: 1
                                }
                                onClicked: {
                                    if (backend && modelData.worktree_path) {
                                        backend.open_path_in_explorer(modelData.worktree_path);
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    // =========================================================================
    // 3. PATH 2: Standby Migration to Local Git Instance (Forgejo)
    // =========================================================================
    Rectangle {
        Layout.fillWidth: true
        implicitHeight: path2Col.implicitHeight + 36
        color: "#161b22"
        radius: 8
        border.color: "#30363d"
        border.width: 1

        ColumnLayout {
            id: path2Col
            anchors.fill: parent
            anchors.margins: 18
            spacing: 14

            RowLayout {
                Layout.fillWidth: true
                spacing: 10

                Text { text: "🚀"; font.pixelSize: 20 }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 2
                    Text {
                        text: "Path 2: Standby Migration to Local Git Instance (Forgejo / Gitea)"
                        font.family: "Segoe UI, sans-serif"
                        font.pixelSize: 15
                        font.weight: Font.Bold
                        color: "#f0f6fc"
                    }
                    Text {
                        text: "Provisions the target Forgejo Organization and mirrors all Git repositories and submodules so your local instance stays ready as a live standby."
                        font.family: "Segoe UI, sans-serif"
                        font.pixelSize: 11
                        color: "#8b949e"
                        wrapMode: Text.WordWrap
                        Layout.fillWidth: true
                    }
                }
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: "#21262d" }

            GridLayout {
                Layout.fillWidth: true
                columns: 4
                rowSpacing: 10
                columnSpacing: 10

                Text { text: "Forgejo URL:"; font.pixelSize: 12; font.weight: Font.DemiBold; color: "#c9d1d9" }
                TextField {
                    id: forgejoUrlInput
                    Layout.fillWidth: true
                    implicitHeight: 34
                    font.family: "Consolas, monospace"; font.pixelSize: 12
                    text: backend ? backend.forgejoUrl : ""
                    placeholderText: "http://localhost:3000"
                    placeholderTextColor: "#484f58"; color: "#f0f6fc"
                    background: Rectangle {
                        color: "#0d1117"; radius: 6
                        border.color: forgejoUrlInput.activeFocus ? "#58a6ff" : "#30363d"; border.width: 1
                    }
                    onEditingFinished: if (backend) backend.forgejoUrl = forgejoUrlInput.text
                }

                Text { text: "Target Org:"; font.pixelSize: 12; font.weight: Font.DemiBold; color: "#c9d1d9" }
                TextField {
                    id: forgejoOrgInput
                    Layout.fillWidth: true
                    implicitHeight: 34
                    font.family: "Consolas, monospace"; font.pixelSize: 12
                    text: backend ? backend.forgejoOrg : ""
                    placeholderText: "Organization name (defaults to project)"
                    placeholderTextColor: "#484f58"; color: "#f0f6fc"
                    background: Rectangle {
                        color: "#0d1117"; radius: 6
                        border.color: forgejoOrgInput.activeFocus ? "#58a6ff" : "#30363d"; border.width: 1
                    }
                    onEditingFinished: if (backend) backend.forgejoOrg = forgejoOrgInput.text
                }

                Text { text: "API Token:"; font.pixelSize: 12; font.weight: Font.DemiBold; color: "#c9d1d9" }
                RowLayout {
                    Layout.fillWidth: true
                    spacing: 6
                    TextField {
                        id: forgejoTokenInput
                        Layout.fillWidth: true
                        implicitHeight: 34
                        echoMode: migrationTabRoot.showForgejoToken ? TextInput.Normal : TextInput.Password
                        font.family: "Consolas, monospace"; font.pixelSize: 12
                        text: backend ? backend.forgejoToken : ""
                        placeholderText: "Forgejo Personal Access Token"
                        placeholderTextColor: "#484f58"; color: "#f0f6fc"
                        background: Rectangle {
                            color: "#0d1117"; radius: 6
                            border.color: forgejoTokenInput.activeFocus ? "#58a6ff" : "#30363d"; border.width: 1
                        }
                        onEditingFinished: if (backend) backend.forgejoToken = forgejoTokenInput.text
                    }
                    Button {
                        text: migrationTabRoot.showForgejoToken ? "🙈" : "👁️"
                        implicitWidth: 34; implicitHeight: 34
                        onClicked: migrationTabRoot.showForgejoToken = !migrationTabRoot.showForgejoToken
                    }
                }

                Text { text: "Sync Strategy:"; font.pixelSize: 12; font.weight: Font.DemiBold; color: "#c9d1d9" }
                RowLayout {
                    Layout.fillWidth: true
                    spacing: 8
                    Repeater {
                        model: [
                            { id: "push",        label: "📤 Push from Local Mirror" },
                            { id: "pull_mirror", label: "🔄 Forgejo Pull-Mirror" }
                        ]
                        Rectangle {
                            property bool isCurrentStrat: (backend ? backend.forgejoStrategy : "push") === modelData.id
                            implicitHeight: 32
                            implicitWidth: stratTxt.implicitWidth + 20
                            radius: 6
                            color: isCurrentStrat ? "#16243b" : "#0d1117"
                            border.color: isCurrentStrat ? "#58a6ff" : "#30363d"
                            border.width: 1
                            Text {
                                id: stratTxt
                                anchors.centerIn: parent
                                text: modelData.label
                                font.pixelSize: 11
                                font.weight: parent.isCurrentStrat ? Font.Bold : Font.Normal
                                color: parent.isCurrentStrat ? "#58a6ff" : "#8b949e"
                            }
                            MouseArea {
                                anchors.fill: parent
                                cursorShape: Qt.PointingHandCursor
                                onClicked: if (backend) backend.forgejoStrategy = modelData.id
                            }
                        }
                    }
                }
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 10

                Button {
                    text: "🔌 Test Forgejo Connection"
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    contentItem: Text {
                        text: parent.text; font: parent.font; color: "#f0f6fc"
                        horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        implicitHeight: 34; implicitWidth: 190; radius: 6
                        color: parent.hovered ? "#30363d" : "#21262d"
                        border.color: parent.hovered ? "#58a6ff" : "#30363d"; border.width: 1
                    }
                    onClicked: {
                        if (!backend) return;
                        backend.forgejoUrl = forgejoUrlInput.text;
                        backend.forgejoToken = forgejoTokenInput.text;
                        backend.forgejoOrg = forgejoOrgInput.text;
                        var res = backend.testForgejoConnection(forgejoUrlInput.text, forgejoTokenInput.text);
                        if (res && res.success) {
                            migrationTabRoot.forgejoConnSuccess = true;
                            migrationTabRoot.forgejoConnStatusText = "✓ Connected (Forgejo " + (res.version || "") + (res.username ? " • @" + res.username : "") + ")";
                        } else {
                            migrationTabRoot.forgejoConnSuccess = false;
                            migrationTabRoot.forgejoConnStatusText = "❌ " + ((res && res.error) ? res.error : "Connection failed");
                        }
                    }
                }

                Text {
                    visible: migrationTabRoot.forgejoConnStatusText !== ""
                    text: migrationTabRoot.forgejoConnStatusText
                    font.family: "Segoe UI, sans-serif"
                    font.pixelSize: 11
                    font.weight: Font.DemiBold
                    color: migrationTabRoot.forgejoConnSuccess ? "#3fb950" : "#f85149"
                    elide: Text.ElideRight
                    Layout.fillWidth: true
                }

                Item { Layout.fillWidth: true }

                Button {
                    text: "🚀 Sync Repositories to Forgejo"
                    enabled: backend ? !backend.isBusy : false
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    contentItem: Text {
                        text: parent.text; font: parent.font; color: "#ffffff"
                        horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        implicitHeight: 34; implicitWidth: 215; radius: 6
                        color: parent.hovered ? "#388bfd" : "#1f6feb"
                        border.color: "#58a6ff"; border.width: 1
                    }
                    onClicked: {
                        if (!backend) return;
                        backend.forgejoUrl = forgejoUrlInput.text;
                        backend.forgejoToken = forgejoTokenInput.text;
                        backend.forgejoOrg = forgejoOrgInput.text;
                        backend.syncForgejoAsync(
                            forgejoUrlInput.text,
                            forgejoTokenInput.text,
                            forgejoOrgInput.text,
                            backend.forgejoStrategy,
                            false
                        );
                    }
                }
            }
        }
    }

    // =========================================================================
    // 4. Repository Standby Status Matrix
    // =========================================================================
    Rectangle {
        Layout.fillWidth: true
        visible: migrationTabRoot.migrationStatusEntries.length > 0
        implicitHeight: statusMatrixCol.implicitHeight + 36
        color: "#161b22"
        radius: 8
        border.color: "#30363d"
        border.width: 1

        ColumnLayout {
            id: statusMatrixCol
            anchors.fill: parent
            anchors.margins: 18
            spacing: 10

            RowLayout {
                Layout.fillWidth: true
                spacing: 10

                Text {
                    text: "📋 Repository Backup & Standby Status (" + migrationTabRoot.filteredMigrationStatusEntries.length + " / " + migrationTabRoot.migrationStatusEntries.length + ")"
                    font.family: "Segoe UI, sans-serif"
                    font.pixelSize: 14
                    font.weight: Font.Bold
                    color: "#f0f6fc"
                }

                Item { Layout.fillWidth: true }

                // Filter Chips (All | OK | Failed/Warn | Pending)
                Repeater {
                    model: [
                        { id: "all",     label: "Alle" },
                        { id: "ok",      label: "✅ OK" },
                        { id: "failed",  label: "⚠️/❌ Fehler" },
                        { id: "pending", label: "⏳ Ausstehend" }
                    ]

                    Rectangle {
                        property bool isSel: migrationTabRoot.repoStatusFilter === modelData.id
                        implicitHeight: 26
                        implicitWidth: fChipTxt.implicitWidth + 16
                        radius: 13
                        color: isSel ? "#16243b" : "#0d1117"
                        border.color: isSel ? "#58a6ff" : "#30363d"
                        border.width: 1

                        Text {
                            id: fChipTxt
                            anchors.centerIn: parent
                            text: modelData.label
                            font.family: "Segoe UI, sans-serif"
                            font.pixelSize: 11
                            font.weight: parent.isSel ? Font.Bold : Font.Normal
                            color: parent.isSel ? "#58a6ff" : "#8b949e"
                        }

                        MouseArea {
                            anchors.fill: parent
                            cursorShape: Qt.PointingHandCursor
                            onClicked: migrationTabRoot.repoStatusFilter = modelData.id
                        }
                    }
                }

                TextField {
                    id: repoFilterInput
                    implicitWidth: 210
                    implicitHeight: 28
                    font.family: "Segoe UI, sans-serif"
                    font.pixelSize: 11
                    placeholderText: "🔍 Repository filtern..."
                    placeholderTextColor: "#484f58"
                    color: "#f0f6fc"
                    text: migrationTabRoot.repoFilterQuery
                    onTextChanged: migrationTabRoot.repoFilterQuery = text
                    background: Rectangle {
                        color: "#0d1117"; radius: 6
                        border.color: repoFilterInput.activeFocus ? "#58a6ff" : "#30363d"; border.width: 1
                    }
                }
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: "#21262d" }

            Repeater {
                model: migrationTabRoot.filteredMigrationStatusEntries

                Rectangle {
                    readonly property var modWorktreeEntry: (migrationTabRoot.modifiedWorktreesByName && modelData.repo_name)
                        ? (migrationTabRoot.modifiedWorktreesByName[modelData.repo_name] || null)
                        : null
                    Layout.fillWidth: true
                    implicitHeight: 42
                    radius: 6
                    color: "#0d1117"
                    border.color: modelData.local_status === "FAILED" ? "#6e2626" : ((modelData.local_status === "SUBMODULE_WARN" || modWorktreeEntry) ? "#5a3e1b" : "#21262d")
                    border.width: 1

                    RowLayout {
                        anchors.fill: parent
                        anchors.leftMargin: 12
                        anchors.rightMargin: 12
                        spacing: 10

                        Text {
                            text: modelData.repo_name || ""
                            font.family: "Segoe UI, sans-serif"
                            font.pixelSize: 12
                            font.weight: Font.Bold
                            color: "#f0f6fc"
                            Layout.preferredWidth: 220
                            elide: Text.ElideRight
                        }

                        Rectangle {
                            implicitHeight: 20
                            implicitWidth: locBadge.implicitWidth + 12
                            radius: 10
                            color: modelData.local_status === "OK" ? "#162b20" : (modelData.local_status === "FAILED" ? "#3c1e1e" : (modelData.local_status === "SUBMODULE_WARN" ? "#3d2800" : "#21262d"))
                            border.color: modelData.local_status === "OK" ? "#238636" : (modelData.local_status === "FAILED" ? "#f85149" : (modelData.local_status === "SUBMODULE_WARN" ? "#d29922" : "#30363d"))
                            border.width: 1
                            Text {
                                id: locBadge
                                anchors.centerIn: parent
                                text: "Local: " + (modelData.local_status || "PENDING")
                                font.pixelSize: 10; font.weight: Font.Bold
                                color: modelData.local_status === "OK" ? "#3fb950" : (modelData.local_status === "FAILED" ? "#f85149" : (modelData.local_status === "SUBMODULE_WARN" ? "#f0883e" : "#8b949e"))
                            }
                        }

                        Rectangle {
                            implicitHeight: 20
                            implicitWidth: fgBadge.implicitWidth + 12
                            radius: 10
                            color: modelData.forgejo_status === "OK" ? "#16243b" : (modelData.forgejo_status === "FAILED" ? "#3c1e1e" : "#21262d")
                            border.color: modelData.forgejo_status === "OK" ? "#388bfd" : (modelData.forgejo_status === "FAILED" ? "#f85149" : "#30363d")
                            border.width: 1
                            Text {
                                id: fgBadge
                                anchors.centerIn: parent
                                text: "Forgejo: " + (modelData.forgejo_status || "PENDING")
                                font.pixelSize: 10; font.weight: Font.Bold
                                color: modelData.forgejo_status === "OK" ? "#58a6ff" : (modelData.forgejo_status === "FAILED" ? "#f85149" : "#8b949e")
                            }
                        }

                        Rectangle {
                            id: modWorktreeBadge
                            visible: !!(migrationTabRoot.modifiedWorktreesByName && modelData.repo_name && migrationTabRoot.modifiedWorktreesByName[modelData.repo_name])
                            readonly property var entry: visible ? migrationTabRoot.modifiedWorktreesByName[modelData.repo_name] : null
                            implicitHeight: 20
                            implicitWidth: modWorktreeBadgeTxt.implicitWidth + 12
                            radius: 10
                            color: "#3d2800"
                            border.color: "#d29922"
                            border.width: 1
                            Text {
                                id: modWorktreeBadgeTxt
                                anchors.centerIn: parent
                                text: {
                                    var e = modWorktreeBadge.entry;
                                    if (!e) return "";
                                    if (e.has_uncommitted_changes && e.has_unpushed_commits) return "✏️ Modified / ⬆️ Push";
                                    if (e.has_uncommitted_changes) return "✏️ Modified";
                                    return "⬆️ Push";
                                }
                                font.pixelSize: 10; font.weight: Font.Bold
                                color: "#f0883e"
                            }
                            MouseArea {
                                anchors.fill: parent
                                hoverEnabled: true
                                ToolTip.visible: containsMouse && !!(modWorktreeBadge.entry && modWorktreeBadge.entry.hint)
                                ToolTip.text: modWorktreeBadge.entry ? (modWorktreeBadge.entry.hint || "") : ""
                            }
                        }

                        Text {
                            text: modelData.last_error ? ("⚠️ " + modelData.last_error) : (modelData.local_worktree_path || modelData.local_mirror_path || "")
                            font.family: "Consolas, monospace"
                            font.pixelSize: 10
                            color: modelData.last_error ? "#f85149" : "#8b949e"
                            elide: Text.ElideMiddle
                            Layout.fillWidth: true
                        }

                        // Open Worktree in VSCode Button (if worktree exists)
                        Button {
                            visible: !!(modelData.local_worktree_path && modelData.local_worktree_path !== "")
                            text: "💻"
                            font.pixelSize: 11
                            ToolTip.visible: hovered
                            ToolTip.text: "Worktree in VSCode öffnen: " + (modelData.local_worktree_path || "")
                            contentItem: Text {
                                text: parent.text; font: parent.font; color: "#58a6ff"
                                horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                            }
                            background: Rectangle {
                                implicitHeight: 26; implicitWidth: 30; radius: 5
                                color: parent.hovered ? "#1f324d" : "#16243b"
                                border.color: "#388bfd"; border.width: 1
                            }
                            onClicked: {
                                if (backend && modelData.local_worktree_path) {
                                    backend.open_path_in_vscode(modelData.local_worktree_path);
                                }
                            }
                        }

                        // Open Local Backup Folder Button (if present)
                        Button {
                            visible: !!(modelData.local_worktree_path || modelData.local_mirror_path)
                            text: "📂"
                            font.pixelSize: 11
                            ToolTip.visible: hovered
                            ToolTip.text: "Lokalen Backup-Ordner öffnen: " + (modelData.local_worktree_path || modelData.local_mirror_path || "")
                            contentItem: Text {
                                text: parent.text; font: parent.font; color: "#c9d1d9"
                                horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                            }
                            background: Rectangle {
                                implicitHeight: 26; implicitWidth: 30; radius: 5
                                color: parent.hovered ? "#30363d" : "#161b22"
                                border.color: "#30363d"; border.width: 1
                            }
                            onClicked: {
                                var p = modelData.local_worktree_path || modelData.local_mirror_path || "";
                                if (backend && p !== "") backend.open_path_in_explorer(p);
                            }
                        }

                        // Per-Repository Local Backup / Sync Button
                        Button {
                            text: modelData.local_status === "FAILED" ? "🔁 Retry Sync" : "🔄 Sync"
                            enabled: backend ? !backend.isBusy : false
                            font.pixelSize: 11
                            font.weight: Font.DemiBold
                            ToolTip.visible: hovered
                            ToolTip.text: "Nur '" + (modelData.repo_name || "") + "' lokal synchronisieren / aktualisieren (" + (backend ? backend.backupMode : "both") + ")"
                            contentItem: Text {
                                text: parent.text; font: parent.font
                                color: modelData.local_status === "FAILED" ? "#ffffff" : "#58a6ff"
                                horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                            }
                            background: Rectangle {
                                implicitHeight: 26
                                implicitWidth: modelData.local_status === "FAILED" ? 92 : 72
                                radius: 5
                                color: modelData.local_status === "FAILED"
                                    ? (parent.hovered ? "#da3633" : "#b62324")
                                    : (parent.hovered ? "#1f324d" : "#16243b")
                                border.color: modelData.local_status === "FAILED" ? "#f85149" : "#388bfd"
                                border.width: 1
                            }
                            onClicked: {
                                if (backend) {
                                    backend.backupTargetDir = backupDirInput.text;
                                    backend.backupSingleRepositoryAsync(modelData.repo_id || modelData.repo_name || "", true);
                                }
                            }
                        }

                        // Per-Repository Forgejo Sync Button
                        Button {
                            text: "🚀 Forgejo"
                            enabled: backend ? (!backend.isBusy && (forgejoUrlInput.text !== "" || backend.forgejoUrl !== "")) : false
                            font.pixelSize: 11
                            ToolTip.visible: hovered
                            ToolTip.text: "Nur '" + (modelData.repo_name || "") + "' nach Forgejo synchronisieren"
                            contentItem: Text {
                                text: parent.text; font: parent.font
                                color: parent.enabled ? "#c9d1d9" : "#484f58"
                                horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                            }
                            background: Rectangle {
                                implicitHeight: 26; implicitWidth: 80; radius: 5
                                color: parent.hovered && parent.enabled ? "#30363d" : "#161b22"
                                border.color: parent.enabled ? "#30363d" : "#21262d"; border.width: 1
                            }
                            onClicked: {
                                if (backend) {
                                    backend.forgejoUrl = forgejoUrlInput.text;
                                    backend.forgejoToken = forgejoTokenInput.text;
                                    backend.forgejoOrg = forgejoOrgInput.text;
                                    backend.syncSingleRepositoryForgejoAsync(modelData.repo_id || modelData.repo_name || "", true);
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

