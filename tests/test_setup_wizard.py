"""Tests for the Rerunner one-command coding-agent MCP setup wizard."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner
from rerunner.cli import app
from rerunner.setup_wizard import configure_clients, parse_clients

runner = CliRunner()


def test_parse_clients_validation() -> None:
    assert parse_clients("all") == [
        "claude-project",
        "claude",
        "cursor",
        "codex",
        "windsurf",
        "cline",
    ]
    assert parse_clients("cursor, claude-project, cursor") == ["cursor", "claude-project"]


def test_configure_clients_creates_merges_backs_up_and_is_idempotent(tmp_path: Path) -> None:
    project_dir = tmp_path / "repo"
    home_dir = tmp_path / "home"
    project_dir.mkdir()
    home_dir.mkdir()

    # Pre-populate existing .mcp.json and .codex/config.toml to verify non-destructive merge + .bak
    mcp_json = project_dir / ".mcp.json"
    mcp_json.write_text(
        json.dumps({"mcpServers": {"other": {"command": "npx", "args": ["other-mcp"]}}}),
        encoding="utf-8",
    )
    codex_dir = project_dir / ".codex"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text(
        '[mcp_servers.existing]\ncommand = "echo"\nargs = ["hi"]\n',
        encoding="utf-8",
    )

    actions = configure_clients(
        "all",
        project_dir=project_dir,
        home_dir=home_dir,
        command="uvx",
    )
    statuses = {a.client: a.status for a in actions}
    assert statuses == {
        "claude-project": "updated",
        "claude": "created",
        "cursor": "created",
        "codex": "updated",
        "windsurf": "created",
        "cline": "created",
    }

    # Check backup creation on pre-existing files
    assert (project_dir / ".mcp.json.bak").exists()
    assert (codex_dir / "config.toml.bak").exists()

    # Verify JSON configs preserve other servers and add rerunner
    merged_claude = json.loads(mcp_json.read_text(encoding="utf-8"))
    assert "other" in merged_claude["mcpServers"]
    assert merged_claude["mcpServers"]["rerunner"] == {"command": "uvx", "args": ["mcp"]}

    merged_global = json.loads((home_dir / ".claude.json").read_text(encoding="utf-8"))
    assert merged_global["mcpServers"]["rerunner"] == {"command": "uvx", "args": ["mcp"]}

    merged_cursor = json.loads((project_dir / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    assert merged_cursor["mcpServers"]["rerunner"] == {"command": "uvx", "args": ["mcp"]}

    codex_text = (codex_dir / "config.toml").read_text(encoding="utf-8")
    assert "[mcp_servers.existing]" in codex_text
    assert '[mcp_servers.rerunner]\ncommand = "uvx"\nargs = ["mcp"]' in codex_text

    merged_windsurf = json.loads(
        (home_dir / ".codeium" / "windsurf" / "mcp_config.json").read_text(encoding="utf-8")
    )
    assert merged_windsurf["mcpServers"]["rerunner"] == {"command": "uvx", "args": ["mcp"]}

    cline_path = (
        home_dir
        / "AppData"
        / "Roaming"
        / "Code"
        / "User"
        / "globalStorage"
        / "saoudrizwan.claude-dev"
        / "settings"
        / "cline_mcp_settings.json"
    )
    if not cline_path.exists():
        cline_path = (
            home_dir
            / "Library"
            / "Application Support"
            / "Code"
            / "User"
            / "globalStorage"
            / "saoudrizwan.claude-dev"
            / "settings"
            / "cline_mcp_settings.json"
        )
    if not cline_path.exists():
        cline_path = (
            home_dir
            / ".config"
            / "Code"
            / "User"
            / "globalStorage"
            / "saoudrizwan.claude-dev"
            / "settings"
            / "cline_mcp_settings.json"
        )
    merged_cline = json.loads(cline_path.read_text(encoding="utf-8"))
    assert merged_cline["mcpServers"]["rerunner"] == {"command": "uvx", "args": ["mcp"]}

    # Re-running is idempotent
    second_run = configure_clients(
        "all",
        project_dir=project_dir,
        home_dir=home_dir,
        command="uvx",
    )
    assert all(a.status == "unchanged" for a in second_run)


def test_configure_clients_dry_run_does_not_write(tmp_path: Path) -> None:
    actions = configure_clients(
        "claude-project,cursor",
        project_dir=tmp_path,
        home_dir=tmp_path,
        dry_run=True,
    )
    assert all(a.status == "planned" for a in actions)
    assert not (tmp_path / ".mcp.json").exists()
    assert not (tmp_path / ".cursor" / "mcp.json").exists()


def test_cli_setup_command_dry_run_abort_and_yes(tmp_path: Path) -> None:
    dry_res = runner.invoke(
        app,
        ["setup", "--clients", "claude-project", "--project-dir", str(tmp_path), "--dry-run"],
    )
    assert dry_res.exit_code == 0
    assert "PLANNED" in dry_res.output
    assert not (tmp_path / ".mcp.json").exists()

    abort_res = runner.invoke(
        app,
        ["setup", "--clients", "claude-project", "--project-dir", str(tmp_path)],
        input="n\n",
    )
    assert abort_res.exit_code == 0
    assert "cancelled" in abort_res.output.lower()
    assert not (tmp_path / ".mcp.json").exists()

    yes_res = runner.invoke(
        app,
        ["setup", "--clients", "claude-project", "--project-dir", str(tmp_path), "--yes"],
    )
    assert yes_res.exit_code == 0
    data = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert data["mcpServers"]["rerunner"] == {"command": "rerunner", "args": ["mcp"]}


def test_cli_setup_windsurf_dry_run_previews_target_path(tmp_path: Path) -> None:
    res = runner.invoke(
        app,
        ["setup", "--clients", "windsurf", "--project-dir", str(tmp_path), "--dry-run"],
    )
    assert res.exit_code == 0
    assert "PLANNED" in res.output
    assert "windsurf" in res.output
    assert str(Path(".codeium") / "windsurf" / "mcp_config.json") in res.output
    assert not (tmp_path / ".codeium").exists()


def test_configure_clients_windsurf_cline_backup_and_idempotent(tmp_path: Path) -> None:
    project_dir = tmp_path / "repo"
    home_dir = tmp_path / "home"
    project_dir.mkdir()
    home_dir.mkdir()

    windsurf_path = home_dir / ".codeium" / "windsurf" / "mcp_config.json"
    windsurf_path.parent.mkdir(parents=True)
    windsurf_path.write_text(
        json.dumps({"mcpServers": {"other": {"command": "npx", "args": ["other-mcp"]}}}),
        encoding="utf-8",
    )

    actions = configure_clients(
        "windsurf,cline",
        project_dir=project_dir,
        home_dir=home_dir,
    )
    statuses = {a.client: a.status for a in actions}
    assert statuses == {"windsurf": "updated", "cline": "created"}
    assert Path(f"{windsurf_path}.bak").exists()

    merged = json.loads(windsurf_path.read_text(encoding="utf-8"))
    assert merged["mcpServers"]["other"] == {"command": "npx", "args": ["other-mcp"]}
    assert merged["mcpServers"]["rerunner"] == {"command": "rerunner", "args": ["mcp"]}

    second_run = configure_clients(
        "windsurf,cline",
        project_dir=project_dir,
        home_dir=home_dir,
    )
    assert all(a.status == "unchanged" for a in second_run)


def test_cli_setup_codex_ignores_commented_table_header(tmp_path: Path) -> None:
    import tomllib

    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    original = '# Example: [mcp_servers.rerunner]\n[mcp_servers.existing]\ncommand = "echo"\n'
    config.write_text(original, encoding="utf-8")

    result = runner.invoke(
        app, ["setup", "--clients", "codex", "--project-dir", str(tmp_path), "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert Path(f"{config}.bak").read_text(encoding="utf-8") == original
    assert config.read_text(encoding="utf-8").startswith(original)
    assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"] == {
        "existing": {"command": "echo"},
        "rerunner": {"command": "rerunner", "args": ["mcp"]},
    }


def test_cli_setup_codex_updates_quoted_table_without_duplicate(tmp_path: Path) -> None:
    import tomllib

    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    original = '[mcp_servers."rerunner"] # existing server\ncommand = "old"\nargs = ["mcp"]\n[mcp_servers.other]\ncommand = "echo"\n'
    config.write_text(original, encoding="utf-8")
    args = ["setup", "--clients", "codex", "--project-dir", str(tmp_path), "--yes"]

    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert Path(f"{config}.bak").read_text(encoding="utf-8") == original
    assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"] == {
        "other": {"command": "echo"},
        "rerunner": {"command": "rerunner", "args": ["mcp"]},
    }
    unchanged = config.read_bytes()
    assert runner.invoke(app, args).exit_code == 0
    assert config.read_bytes() == unchanged


def test_cli_setup_codex_preserves_inline_table_on_unsupported_update(tmp_path: Path) -> None:
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    original = '[mcp_servers]\nrerunner = {command = "old", args = ["mcp"]}\n'
    config.write_text(original, encoding="utf-8")

    result = runner.invoke(
        app, ["setup", "--clients", "codex", "--project-dir", str(tmp_path), "--yes"]
    )
    assert result.exit_code == 1
    assert "Setup error" in result.output
    assert config.read_text(encoding="utf-8") == original
    assert not Path(f"{config}.bak").exists()


def test_cli_setup_codex_keeps_existing_extra_settings(tmp_path: Path) -> None:
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    original = (
        '[mcp_servers.rerunner]\ncommand = "rerunner"\nargs = ["mcp"]\nstartup_timeout_sec = 30\n'
    )
    config.write_text(original, encoding="utf-8")
    args = ["setup", "--clients", "codex", "--project-dir", str(tmp_path), "--yes"]

    # Same effective configuration is unchanged even when it has extra settings.
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert config.read_text(encoding="utf-8") == original
    assert not Path(f"{config}.bak").exists()

    # Do not replace the whole table if doing so would lose an extra setting.
    result = runner.invoke(app, [*args, "--command", "uvx"])
    assert result.exit_code == 1
    assert "Setup error" in result.output
    assert config.read_text(encoding="utf-8") == original
    assert not Path(f"{config}.bak").exists()
