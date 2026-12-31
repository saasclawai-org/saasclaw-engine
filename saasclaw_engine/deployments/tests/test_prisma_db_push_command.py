"""`prisma db push` during deploys must match the project's Prisma major (2026-12-31).

Prisma 7 removed `--skip-generate`: with the flag it prints the command help and exits 1,
which failed the first live deploy of the refreshed Next.js template.
"""
import json

import pytest

from saasclaw_engine.deployments import deploy_node


def _pkg(tmp_path, spec, section='devDependencies'):
    pkg = {section: {'prisma': spec}} if spec is not None else {}
    (tmp_path / 'package.json').write_text(json.dumps(pkg))


@pytest.mark.parametrize('spec,expected', [
    ('^6.0', 6), ('~5.6.0', 5), ('^7.10.1', 7), ('8.0.1', 8),
    ('latest', None), ('', None), (None, None),
])
def test_prisma_major(tmp_path, spec, expected):
    _pkg(tmp_path, spec)
    assert deploy_node._prisma_major(tmp_path) == expected


def test_prisma_major_reads_the_dependencies_section_too(tmp_path):
    _pkg(tmp_path, '^7.0', section='dependencies')
    assert deploy_node._prisma_major(tmp_path) == 7


def test_push_command_prisma6_keeps_the_flag(tmp_path):
    _pkg(tmp_path, '^6.0')
    assert deploy_node._prisma_db_push_command(tmp_path) == 'npx prisma db push --skip-generate'


def test_push_command_prisma7_has_no_flag(tmp_path):
    _pkg(tmp_path, '^7.10.1')
    assert deploy_node._prisma_db_push_command(tmp_path) == 'npx prisma db push'


def test_push_command_unknown_major_keeps_the_old_behaviour(tmp_path):
    assert deploy_node._prisma_db_push_command(tmp_path) == 'npx prisma db push --skip-generate'


def test_malformed_package_json_is_unknown(tmp_path):
    (tmp_path / 'package.json').write_text('{not json')
    assert deploy_node._prisma_major(tmp_path) is None
