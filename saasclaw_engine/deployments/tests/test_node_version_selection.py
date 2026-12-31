"""Node version selection for deploys (2026-12-31 regression).

`engines.node` ranges like ">=22.23.4" are minimums with a minor/patch part. The old
resolver looked at the major only and probed /usr/bin/node (not the Node on the deploy
PATH), so ">=22.23.4" resolved to the fnm-managed 22.23.0 — which Astro 7 rejects.
"""
import json

import pytest

from saasclaw_engine.deployments import deploy_node

# what `_installed_node_versions()` reports on the server today: one fnm-managed Node,
# and the Node on the deploy PATH (managed=None)
INSTALLED = [((22, 23, 0), '22.23.0'), ((24, 18, 1), None)]


@pytest.fixture
def installed(monkeypatch):
    monkeypatch.setattr(deploy_node, '_installed_node_versions', lambda: list(INSTALLED))


class TestResolveNodeMinimum:
    def test_system_node_when_managed_node_is_too_old(self, installed):
        assert deploy_node._resolve_node_minimum((22, 23, 4)) == 'system'

    def test_oldest_satisfying_node_wins(self, installed):
        # keeps the previous behaviour: ">=18" still builds on the managed Node 22
        assert deploy_node._resolve_node_minimum((18, 0, 0)) == '22.23.0'

    def test_exact_version_match_counts_as_satisfied(self, installed):
        assert deploy_node._resolve_node_minimum((22, 23, 0)) == '22.23.0'

    def test_nothing_installed_satisfies(self, installed):
        assert deploy_node._resolve_node_minimum((26, 0, 0)) is None

    def test_no_node_at_all(self, monkeypatch):
        monkeypatch.setattr(deploy_node, '_installed_node_versions', lambda: [])
        assert deploy_node._resolve_node_minimum((18, 0, 0)) is None


class TestDetectNodeVersion:
    def _pkg(self, tmp_path, spec):
        (tmp_path / 'package.json').write_text(json.dumps({'engines': {'node': spec}}))

    def test_full_minimum_uses_the_system_node(self, tmp_path, installed):
        self._pkg(tmp_path, '>=22.23.4')
        assert deploy_node._detect_node_version(tmp_path) is None

    def test_major_only_minimum_keeps_the_managed_node(self, tmp_path, installed):
        self._pkg(tmp_path, '>=18')
        assert deploy_node._detect_node_version(tmp_path) == '22.23.0'

    def test_unsatisfied_minimum_falls_back_to_the_major(self, tmp_path, installed):
        # the tool then reports its own "node not supported" error in the deploy log
        self._pkg(tmp_path, '>=26.1.0')
        assert deploy_node._detect_node_version(tmp_path) == '26'

    def test_exact_pin_unchanged(self, tmp_path, installed):
        self._pkg(tmp_path, '22.x')
        assert deploy_node._detect_node_version(tmp_path) == '22'

    def test_node_version_file_still_wins(self, tmp_path, installed):
        (tmp_path / '.node-version').write_text('22\n')
        self._pkg(tmp_path, '>=22.23.4')
        assert deploy_node._detect_node_version(tmp_path) == '22'

    def test_no_engines_means_system_default(self, tmp_path, installed):
        self._pkg(tmp_path, '')
        assert deploy_node._detect_node_version(tmp_path) is None


class TestNodeBinaryPath:
    def test_matches_full_and_major_versions(self, tmp_path, monkeypatch):
        bin_dir = tmp_path / 'node-versions' / 'v22.23.0' / 'installation' / 'bin'
        bin_dir.mkdir(parents=True)
        monkeypatch.setattr(deploy_node, 'FNM_PATH', str(tmp_path))
        assert deploy_node._node_binary_path('22.23.0') == str(bin_dir)
        assert deploy_node._node_binary_path('22') == str(bin_dir)
        assert deploy_node._node_binary_path('20') is None


class TestInstalledNodeVersions:
    def test_reads_fnm_dirs_and_the_path_node(self, tmp_path, monkeypatch):
        (tmp_path / 'node-versions' / 'v22.23.0' / 'installation' / 'bin').mkdir(parents=True)
        (tmp_path / 'node-versions' / 'v20.20.2' / 'installation').mkdir(parents=True)   # no bin -> ignored
        (tmp_path / 'node-versions' / 'aliases').mkdir()
        monkeypatch.setattr(deploy_node, 'FNM_PATH', str(tmp_path))
        monkeypatch.setattr('shutil.which', lambda name: '/usr/local/bin/node' if name == 'node' else None)

        class _R:
            def __init__(self, stdout): self.stdout = stdout
        monkeypatch.setattr('subprocess.run', lambda *a, **k: _R('v24.18.1\n'))

        got = deploy_node._installed_node_versions()
        assert ((22, 23, 0), '22.23.0') in got
        assert ((24, 18, 1), None) in got
        assert len(got) == 2
