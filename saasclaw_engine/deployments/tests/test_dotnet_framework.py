"""Regression tests for .NET target-framework derivation in the deploy path.

net9.0 and net10.0 (and future netX.Y) projects must all deploy: the target
framework is derived from the csproj, the publish command carries --framework,
the systemd unit stays framework-dependent with DOTNET_ROOT set, and a missing
SDK/runtime fails with a clear error naming the missing component.

Pure-logic tests only — no Postgres, systemd, or real dotnet calls.
"""

import json
from pathlib import Path

import pytest

from saasclaw_engine.deployments import deploy_dotnet
from saasclaw_engine.deployments.deploy_infra import _build_unit_text

WEB_CSPROJ_TMPL = """<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup>
    <TargetFramework>{tfm}</TargetFramework>
    <Nullable>enable</Nullable>
    <ImplicitUsings>enable</ImplicitUsings>
  </PropertyGroup>
</Project>
"""

CONSOLE_CSPROJ_TMPL = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>{tfm}</TargetFramework>
  </PropertyGroup>
</Project>
"""


def _write_web_csproj(tmp_path: Path, tfm: str) -> Path:
    csproj = tmp_path / "Project.csproj"
    csproj.write_text(WEB_CSPROJ_TMPL.format(tfm=tfm))
    return csproj


# ── csproj parsing: TargetFramework / TargetFrameworks ────────────────────


class TestTfmVersion:
    def test_net9(self):
        assert deploy_dotnet._tfm_version("net9.0") == (9, 0)

    def test_net10(self):
        assert deploy_dotnet._tfm_version("net10.0") == (10, 0)

    def test_platform_suffix_rejected(self):
        assert deploy_dotnet._tfm_version("net8.0-windows") is None

    def test_non_net_rejected(self):
        assert deploy_dotnet._tfm_version("netstandard2.0") is None
        assert deploy_dotnet._tfm_version("net48") is None

    def test_none_and_garbage(self):
        assert deploy_dotnet._tfm_version(None) is None
        assert deploy_dotnet._tfm_version("") is None
        assert deploy_dotnet._tfm_version("not-a-tfm") is None


class TestPickTargetFramework:
    def test_prefers_highest(self):
        assert deploy_dotnet._pick_target_framework(["net9.0", "net10.0"]) == "net10.0"

    def test_order_does_not_matter(self):
        assert deploy_dotnet._pick_target_framework(["net10.0", "net9.0"]) == "net10.0"

    def test_tie_break_prefers_no_suffix(self):
        assert deploy_dotnet._pick_target_framework(["net8.0-windows", "net8.0"]) == "net8.0"

    def test_skips_non_net_monikers(self):
        assert deploy_dotnet._pick_target_framework(["netstandard2.0", "net9.0"]) == "net9.0"

    def test_all_unusable_returns_none(self):
        assert deploy_dotnet._pick_target_framework(["netstandard2.0"]) is None
        assert deploy_dotnet._pick_target_framework([]) is None


class TestDetectTargetFramework:
    def test_single_target_net9(self, tmp_path):
        _write_web_csproj(tmp_path, "net9.0")
        assert deploy_dotnet._detect_target_framework(tmp_path) == "net9.0"

    def test_single_target_net10(self, tmp_path):
        _write_web_csproj(tmp_path, "net10.0")
        assert deploy_dotnet._detect_target_framework(tmp_path) == "net10.0"

    def test_multi_target_prefers_highest(self, tmp_path):
        (tmp_path / "Project.csproj").write_text(
            '<Project Sdk="Microsoft.NET.Sdk.Web">\n'
            "  <PropertyGroup>\n"
            "    <TargetFrameworks>net9.0;net10.0</TargetFrameworks>\n"
            "  </PropertyGroup>\n"
            "</Project>\n"
        )
        assert deploy_dotnet._detect_target_framework(tmp_path) == "net10.0"

    def test_multi_target_reversed_order(self, tmp_path):
        (tmp_path / "Project.csproj").write_text(
            '<Project Sdk="Microsoft.NET.Sdk.Web">\n'
            "  <PropertyGroup>\n"
            "    <TargetFrameworks>net10.0;net9.0</TargetFrameworks>\n"
            "  </PropertyGroup>\n"
            "</Project>\n"
        )
        assert deploy_dotnet._detect_target_framework(tmp_path) == "net10.0"

    def test_platform_suffix_multi_target(self, tmp_path):
        (tmp_path / "Project.csproj").write_text(
            '<Project Sdk="Microsoft.NET.Sdk">\n'
            "  <PropertyGroup>\n"
            "    <TargetFrameworks>net8.0;net8.0-windows</TargetFrameworks>\n"
            "  </PropertyGroup>\n"
            "</Project>\n"
        )
        assert deploy_dotnet._detect_target_framework(tmp_path) == "net8.0"

    def test_non_net_target_returns_none(self, tmp_path):
        _write_web_csproj(tmp_path, "netstandard2.0")
        assert deploy_dotnet._detect_target_framework(tmp_path) is None

    def test_no_csproj_returns_none(self, tmp_path):
        assert deploy_dotnet._detect_target_framework(tmp_path) is None

    def test_whitespace_tolerant(self, tmp_path):
        (tmp_path / "Project.csproj").write_text(
            '<Project Sdk="Microsoft.NET.Sdk.Web">\n'
            "  <PropertyGroup>\n"
            "    <TargetFramework>\n      net10.0\n    </TargetFramework>\n"
            "  </PropertyGroup>\n"
            "</Project>\n"
        )
        assert deploy_dotnet._detect_target_framework(tmp_path) == "net10.0"

    def test_nested_csproj_found_recursively(self, tmp_path):
        sub = tmp_path / "src" / "App"
        sub.mkdir(parents=True)
        (sub / "App.csproj").write_text(WEB_CSPROJ_TMPL.format(tfm="net10.0"))
        assert deploy_dotnet._detect_target_framework(tmp_path) == "net10.0"

    def test_bin_obj_csproj_ignored(self, tmp_path):
        obj = tmp_path / "obj"
        obj.mkdir()
        (obj / "restore.csproj.nuget.g.props").write_text("junk")
        nested = tmp_path / "bin" / "Debug"
        nested.mkdir(parents=True)
        (nested / "Generated.csproj").write_text(CONSOLE_CSPROJ_TMPL.format(tfm="net9.0"))
        # No real csproj at root or in source dirs -> None
        assert deploy_dotnet._detect_target_framework(tmp_path) is None


# ── publish command line per framework ────────────────────────────────────


class TestBuildPublishCommand:
    def test_net9(self, tmp_path):
        cmd = deploy_dotnet._build_publish_command("/usr/local/bin/dotnet", tmp_path / "publish", "net9.0")
        assert cmd == f"/usr/local/bin/dotnet publish -c Release --framework net9.0 -o {tmp_path / 'publish'}"

    def test_net10(self, tmp_path):
        cmd = deploy_dotnet._build_publish_command("/usr/local/bin/dotnet", tmp_path / "publish", "net10.0")
        assert cmd == f"/usr/local/bin/dotnet publish -c Release --framework net10.0 -o {tmp_path / 'publish'}"

    def test_unknown_framework_omits_flag(self, tmp_path):
        cmd = deploy_dotnet._build_publish_command("/usr/local/bin/dotnet", tmp_path / "publish", None)
        assert "--framework" not in cmd
        assert cmd == f"/usr/local/bin/dotnet publish -c Release -o {tmp_path / 'publish'}"


# ── systemd unit text ─────────────────────────────────────────────────────


class TestSystemdUnitText:
    EXPECTED_EXEC_START = "/usr/local/bin/dotnet Project.dll --urls http://0.0.0.0:8123"

    @pytest.mark.parametrize("tfm", ["net9.0", "net10.0"])
    def test_dotnet_unit_for_each_framework(self, tmp_path, tfm):
        # The unit is framework-dependent (global muxer + shared runtime),
        # so the same shape is expected for net9.0 and net10.0 projects.
        publish_dir = tmp_path / "publish"
        unit = _build_unit_text(
            service_name=f"saasclaw-myapp-preview",
            cwd=str(publish_dir),
            env_file=str(publish_dir / ".env"),
            exec_start=self.EXPECTED_EXEC_START,
            description="SaaSClaw .NET app for saasclaw-myapp-preview",
            environment_lines=[f"Environment=DOTNET_ROOT={deploy_dotnet._DOTNET_INSTALL_DIR}"],
        )
        assert "Description=SaaSClaw .NET app for saasclaw-myapp-preview" in unit
        assert f"WorkingDirectory={publish_dir}" in unit
        assert f"Environment=DOTNET_ROOT={deploy_dotnet._DOTNET_INSTALL_DIR}" in unit
        assert f"EnvironmentFile={publish_dir / '.env'}" in unit
        assert f"ExecStart={self.EXPECTED_EXEC_START}" in unit
        assert "User=saasclaw" in unit
        assert "Restart=always" in unit

    def test_unit_without_environment_lines(self):
        unit = _build_unit_text("svc", "/opt/app", None, "/bin/true")
        assert "Environment=" not in unit
        assert "EnvironmentFile=" not in unit
        assert "ExecStart=/bin/true" in unit


# ── missing SDK / runtime fails with a clear message ─────────────────────


class TestEnsureFrameworkToolchain:
    def _run(self, tmp_path, monkeypatch, tfm, sdks, netcore, aspnet):
        _write_web_csproj(tmp_path, tfm)
        monkeypatch.setattr(deploy_dotnet, "_dotnet_sdk_versions", lambda d: list(sdks))
        monkeypatch.setattr(deploy_dotnet, "_dotnet_runtime_versions",
                            lambda d, name: list(netcore) if name == "Microsoft.NETCore.App" else list(aspnet))
        log = tmp_path / "deploy.log"
        log.write_text("")
        deploy_dotnet._ensure_framework_toolchain("/usr/local/bin/dotnet", tmp_path, tfm, log)
        return log.read_text()

    def test_passes_when_sdk_and_runtimes_present_net10(self, tmp_path, monkeypatch):
        log = self._run(tmp_path, monkeypatch, "net10.0",
                        sdks=["9.0.315", "10.0.405"],
                        netcore=["9.0.17", "10.0.16"],
                        aspnet=["9.0.17", "10.0.16"])
        assert "toolchain OK for net10.0" in log

    def test_passes_net9_alongside_net10(self, tmp_path, monkeypatch):
        log = self._run(tmp_path, monkeypatch, "net9.0",
                        sdks=["9.0.315", "10.0.405"],
                        netcore=["9.0.17", "10.0.16"],
                        aspnet=["9.0.17", "10.0.16"])
        assert "toolchain OK for net9.0" in log

    def test_missing_sdk_fails_clearly_net10(self, tmp_path, monkeypatch):
        with pytest.raises(RuntimeError) as exc:
            self._run(tmp_path, monkeypatch, "net10.0",
                      sdks=["9.0.315"],
                      netcore=["9.0.17"],
                      aspnet=["9.0.17"])
        msg = str(exc.value)
        assert "SDK 10.0" in msg
        assert "net10.0" in msg
        assert "9.0.315" in msg  # installed SDKs listed for diagnosis

    def test_missing_netcore_runtime_fails_clearly(self, tmp_path, monkeypatch):
        with pytest.raises(RuntimeError) as exc:
            self._run(tmp_path, monkeypatch, "net10.0",
                      sdks=["10.0.405"],
                      netcore=["9.0.17"],
                      aspnet=["10.0.16"])
        msg = str(exc.value)
        assert "Microsoft.NETCore.App 10.0" in msg

    def test_missing_aspnet_runtime_fails_for_web_project(self, tmp_path, monkeypatch):
        with pytest.raises(RuntimeError) as exc:
            self._run(tmp_path, monkeypatch, "net10.0",
                      sdks=["10.0.405"],
                      netcore=["10.0.16"],
                      aspnet=["9.0.17"])
        msg = str(exc.value)
        assert "Microsoft.AspNetCore.App 10.0" in msg

    def test_non_web_project_ignores_aspnet_runtime(self, tmp_path, monkeypatch):
        (tmp_path / "Project.csproj").write_text(CONSOLE_CSPROJ_TMPL.format(tfm="net10.0"))
        monkeypatch.setattr(deploy_dotnet, "_dotnet_sdk_versions", lambda d: ["10.0.405"])
        monkeypatch.setattr(deploy_dotnet, "_dotnet_runtime_versions",
                            lambda d, name: ["10.0.16"] if name == "Microsoft.NETCore.App" else [])
        log = tmp_path / "deploy.log"
        log.write_text("")
        deploy_dotnet._ensure_framework_toolchain("/usr/local/bin/dotnet", tmp_path, "net10.0", log)
        assert "toolchain OK for net10.0" in log.read_text()

    def test_non_net_tfm_is_noop(self, tmp_path, monkeypatch):
        _write_web_csproj(tmp_path, "netstandard2.0")
        monkeypatch.setattr(deploy_dotnet, "_dotnet_sdk_versions",
                            lambda d: (_ for _ in ()).throw(AssertionError("should not be called")))
        monkeypatch.setattr(deploy_dotnet, "_dotnet_runtime_versions",
                            lambda d, name: (_ for _ in ()).throw(AssertionError("should not be called")))
        log = tmp_path / "deploy.log"
        log.write_text("")
        deploy_dotnet._ensure_framework_toolchain("/usr/local/bin/dotnet", tmp_path, "netstandard2.0", log)
        assert log.read_text() == ""


# ── global.json conflicts ─────────────────────────────────────────────────


class TestCheckGlobalJson:
    def test_no_global_json_ok(self, tmp_path):
        log = tmp_path / "deploy.log"
        log.write_text("")
        deploy_dotnet._check_global_json(tmp_path, "net10.0", log)

    def test_matching_pin_ok(self, tmp_path):
        (tmp_path / "global.json").write_text(json.dumps({"sdk": {"version": "10.0.405", "rollForward": "latestFeature"}}))
        deploy_dotnet._check_global_json(tmp_path, "net10.0", tmp_path / "log")

    def test_pin_9_with_net10_target_fails(self, tmp_path):
        (tmp_path / "global.json").write_text(json.dumps({"sdk": {"version": "9.0.315"}}))
        with pytest.raises(RuntimeError) as exc:
            deploy_dotnet._check_global_json(tmp_path, "net10.0", tmp_path / "log")
        msg = str(exc.value)
        assert "global.json" in msg
        assert "9.0.315" in msg
        assert "net10.0" in msg

    def test_newer_pinned_sdk_with_older_target_ok(self, tmp_path):
        # A newer SDK can build older targets: pinning SDK 10 for a net9.0 project is valid
        # and must not fail the deploy (only an OLDER pinned SDK than the target fails).
        (tmp_path / "global.json").write_text(json.dumps({"sdk": {"version": "10.0.100"}}))
        deploy_dotnet._check_global_json(tmp_path, "net9.0", tmp_path / "log")

    def test_equal_major_minor_ok(self, tmp_path):
        (tmp_path / "global.json").write_text(json.dumps({"sdk": {"version": "10.0.100"}}))
        deploy_dotnet._check_global_json(tmp_path, "net10.0", tmp_path / "log")

    def test_no_version_key_ok(self, tmp_path):
        (tmp_path / "global.json").write_text(json.dumps({"sdk": {"rollForward": "latestMajor"}}))
        deploy_dotnet._check_global_json(tmp_path, "net10.0", tmp_path / "log")

    def test_malformed_global_json_ok(self, tmp_path):
        (tmp_path / "global.json").write_text("{not json")
        deploy_dotnet._check_global_json(tmp_path, "net10.0", tmp_path / "log")

    def test_skipped_without_target_framework(self, tmp_path):
        (tmp_path / "global.json").write_text(json.dumps({"sdk": {"version": "9.0.315"}}))
        deploy_dotnet._check_global_json(tmp_path, None, tmp_path / "log")


# ── EF history ProductVersion derivation ──────────────────────────────────


class TestDeriveEfProductVersion:
    def test_snapshot_version_wins(self, tmp_path):
        (tmp_path / "AppDbContextModelSnapshot.cs").write_text(
            'modelBuilder\n'
            '    .HasAnnotation("ProductVersion", "9.0.11")\n'
            '    .HasAnnotation("Relational:MaxIdentifierLength", 63);\n')
        assert deploy_dotnet._derive_ef_product_version(tmp_path, "net10.0") == "9.0.11"

    def test_fallback_from_tfm_net10(self, tmp_path):
        assert deploy_dotnet._derive_ef_product_version(tmp_path, "net10.0") == "10.0.0"

    def test_fallback_from_tfm_net9(self, tmp_path):
        assert deploy_dotnet._derive_ef_product_version(tmp_path, "net9.0") == "9.0.0"

    def test_fallback_without_tfm(self, tmp_path):
        assert deploy_dotnet._derive_ef_product_version(tmp_path, None) == "0.0.0"
        assert deploy_dotnet._derive_ef_product_version(tmp_path, "netstandard2.0") == "0.0.0"


# ── SDK install channel derivation ────────────────────────────────────────


class TestSdkInstallChannel:
    def test_install_uses_lts_when_framework_unknown(self, tmp_path, monkeypatch):
        """Without a dotnet binary and without a TFM, install falls back to LTS — never a hardcoded 9.0."""
        log = tmp_path / "deploy.log"
        log.write_text("")
        commands = []

        import saasclaw_engine.deployments.deploy_dotnet as dd
        monkeypatch.setattr("shutil.which", lambda name: None if name == "dotnet" else None)
        monkeypatch.setattr(dd, "_run_command", lambda cmd, cwd, lf, env=None: commands.append(cmd))
        result = dd._ensure_dotnet_sdk(log)
        assert result == "/usr/local/bin/dotnet"
        assert any("--channel LTS" in c for c in commands)
        assert not any("--channel 9.0" in c for c in commands)
        assert "Installing .NET LTS SDK" in log.read_text()

    def test_install_channel_follows_target_framework(self, tmp_path, monkeypatch):
        log = tmp_path / "deploy.log"
        log.write_text("")
        commands = []

        import saasclaw_engine.deployments.deploy_dotnet as dd
        monkeypatch.setattr("shutil.which", lambda name: None)
        monkeypatch.setattr(dd, "_run_command", lambda cmd, cwd, lf, env=None: commands.append(cmd))
        dd._ensure_dotnet_sdk(log, target_framework="net10.0")
        assert any("--channel 10.0" in c for c in commands)
        dd._ensure_dotnet_sdk(log, target_framework="net9.0")
        assert any("--channel 9.0" in c for c in commands)
