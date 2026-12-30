""".NET environment deployment — extracted from service.py.

Handles .NET/ASP.NET Core project detection, SDK installation, and deployment.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from django.conf import settings

from .deploy_infra import (
    _load_env_file, _serialize_env_file, _write_text, _normalize_ownership,
    _run_command, _slugify_system_name, _ensure_app_port,
    _ensure_systemd_service, _ensure_nginx_proxy, _ensure_nginx_spa_proxy,
    _ensure_postgres_database, _wait_for_http_healthcheck, _restart_service,
)

if TYPE_CHECKING:
    from saasclaw_engine.projects.models import Project
    from saasclaw_engine.deployments.models import Deployment, Environment

logger = logging.getLogger(__name__)

# Version-agnostic .NET install root (same location for every SDK version).
_DOTNET_INSTALL_DIR = '/usr/local/share/dotnet'


def _tfm_version(tfm: str):
    """Parse a target framework moniker: 'net10.0' -> (10, 0).

    Returns None for anything that is not a plain netX.Y moniker
    (e.g. netstandard2.0, net48, net8.0-windows).
    """
    m = re.fullmatch(r'net(\d+)\.(\d+)', (tfm or '').strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


def _pick_target_framework(tfms):
    """Pick the deploy framework from a list of monikers (multi-target).

    Prefers the highest netX.Y version; ties go to the moniker without a
    platform suffix (net8.0 over net8.0-windows). Returns None when no
    plain netX.Y moniker is present.
    """
    best = None
    best_ver = None
    for tfm in tfms or []:
        ver = _tfm_version(tfm)
        if ver is None:
            continue
        if (best_ver is None or ver > best_ver
                or (ver == best_ver and '-' not in tfm and '-' in (best or ''))):
            best, best_ver = tfm.strip(), ver
    return best


def _detect_target_framework(repo_path: Path):
    """Derive the deploy target framework from the project's csproj.

    Reads <TargetFramework> / <TargetFrameworks> (multi-target: highest
    version wins). Returns None when no TFM can be derived — the deploy
    then relies on dotnet's default framework resolution instead of
    hardcoding a version.
    """
    csprojs = sorted(repo_path.glob('*.csproj'))
    if not csprojs:
        csprojs = [p for p in repo_path.glob('**/*.csproj')
                   if 'obj' not in p.parts and 'bin' not in p.parts]
    tfms = []
    for csproj in csprojs:
        try:
            content = csproj.read_text(errors='replace')
        except OSError:
            continue
        m = re.search(r'<TargetFramework>\s*([^<\s]+)\s*</TargetFramework>', content)
        if m:
            tfms.append(m.group(1))
        m = re.search(r'<TargetFrameworks>\s*([^<]+?)\s*</TargetFrameworks>', content)
        if m:
            tfms.extend(t.strip() for t in m.group(1).split(';') if t.strip())
    return _pick_target_framework(tfms)


def _dotnet_sdk_versions(dotnet: str):
    """Installed SDK versions as reported by `dotnet --list-sdks` (['9.0.315', ...])."""
    r = subprocess.run([dotnet, '--list-sdks'], capture_output=True, text=True, timeout=30)
    return [line.split()[0] for line in (r.stdout or '').splitlines() if line.strip()]


def _dotnet_runtime_versions(dotnet: str, runtime_name: str):
    """Installed versions of one shared runtime (e.g. Microsoft.NETCore.App)."""
    r = subprocess.run([dotnet, '--list-runtimes'], capture_output=True, text=True, timeout=30)
    versions = []
    for line in (r.stdout or '').splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] == runtime_name:
            versions.append(parts[1])
    return versions


def _csproj_targets_aspnet(repo_path: Path) -> bool:
    """True when the project uses the Web SDK (needs Microsoft.AspNetCore.App to run)."""
    for csproj in repo_path.glob('*.csproj'):
        content = csproj.read_text(errors='replace')
        if re.search(r'<Project\s+Sdk="Microsoft\.NET\.Sdk\.Web"', content, re.IGNORECASE) \
                or 'Microsoft.AspNetCore.App' in content:
            return True
    return False


def _ensure_framework_toolchain(dotnet: str, repo_path: Path, target_framework: str, log_file: Path) -> None:
    """Fail fast when the project's target framework has no matching SDK/runtime.

    The error names exactly which component is missing so the deploy log
    says what to install instead of failing later with a cryptic MSBuild
    or startup error.
    """
    ver = _tfm_version(target_framework)
    if ver is None:
        return
    want = f'{ver[0]}.{ver[1]}'
    sdks = _dotnet_sdk_versions(dotnet)
    if not any(s.startswith(want + '.') for s in sdks):
        raise RuntimeError(
            f'.NET SDK {want}.x is required to build this project '
            f'(TargetFramework={target_framework}) but is not installed. '
            f'Installed SDKs: {", ".join(sdks) or "none"}. '
            f'Install it with: dotnet-install.sh --channel {want} --install-dir {_DOTNET_INSTALL_DIR}'
        )
    runtimes = _dotnet_runtime_versions(dotnet, 'Microsoft.NETCore.App')
    if not any(v.startswith(want + '.') for v in runtimes):
        raise RuntimeError(
            f'.NET runtime Microsoft.NETCore.App {want}.x is required to run this project '
            f'(TargetFramework={target_framework}) but is not installed. '
            f'Installed runtimes: {", ".join(runtimes) or "none"}.'
        )
    if _csproj_targets_aspnet(repo_path):
        aspnet = _dotnet_runtime_versions(dotnet, 'Microsoft.AspNetCore.App')
        if not any(v.startswith(want + '.') for v in aspnet):
            raise RuntimeError(
                f'.NET runtime Microsoft.AspNetCore.App {want}.x is required to run this '
                f'ASP.NET project (TargetFramework={target_framework}) but is not installed. '
                f'Installed runtimes: {", ".join(aspnet) or "none"}.'
            )
    with log_file.open('a', encoding='utf-8') as h:
        h.write(f'.NET toolchain OK for {target_framework} (SDK {want}.x and matching runtimes present)\n')


def _check_global_json(repo_path: Path, target_framework, log_file: Path) -> None:
    """Fail when a pinned global.json SDK is OLDER than the project's target framework.

    An SDK builds its own target framework and older ones, never a newer one — so a
    newer pinned SDK (SDK 10 pinned, project net9.0) is fine and must not fail the deploy.
    """
    gj = repo_path / 'global.json'
    if not target_framework or not gj.is_file():
        return
    ver = _tfm_version(target_framework)
    if ver is None:
        return
    try:
        data = json.loads(gj.read_text(errors='replace'))
        pinned = (data.get('sdk') or {}).get('version')
        pinned_ver = tuple(int(x) for x in str(pinned).split('.')[:2]) if pinned else None
    except (ValueError, AttributeError, TypeError):
        return
    if pinned_ver and pinned_ver < ver:
        raise RuntimeError(
            f'global.json pins .NET SDK {pinned}, which is older than the project\'s target '
            f'framework {target_framework}. Update global.json so the pinned SDK is at '
            f'least {ver[0]}.{ver[1]}.'
        )


def _build_publish_command(dotnet: str, publish_dir, target_framework) -> str:
    """Build the dotnet publish command line for the derived target framework."""
    cmd = f'{dotnet} publish -c Release'
    if target_framework:
        cmd += f' --framework {target_framework}'
    return f'{cmd} -o {publish_dir}'


def _ensure_dotnet_sdk(log_file: Path, repo_path: Path | None = None,
                       target_framework: str | None = None) -> str:
    """Ensure a .NET SDK is installed. Returns the dotnet binary path.

    When ``target_framework`` is given (derived from the csproj), the SDK
    install channel and the toolchain check both follow it — never a
    hardcoded version. When unknown, a missing SDK falls back to the
    current LTS channel.
    """
    import shutil as _shutil
    dotnet = _shutil.which("dotnet")
    if dotnet:
        with log_file.open('a', encoding='utf-8') as h:
            h.write(f'Using existing .NET SDK: {dotnet}\n')
            r = subprocess.run(['dotnet', '--version'], capture_output=True, text=True, timeout=15)
            h.write(f'.NET version: {r.stdout.strip()}\n')
        if target_framework and repo_path is not None:
            _ensure_framework_toolchain(dotnet, repo_path, target_framework, log_file)
        return dotnet
    # Install the SDK matching the project's target framework, or latest LTS.
    channel = 'LTS'
    ver = _tfm_version(target_framework) if target_framework else None
    if ver:
        channel = f'{ver[0]}.{ver[1]}'
    with log_file.open('a', encoding='utf-8') as h:
        h.write(f'Installing .NET {channel} SDK...\n')
    _run_command('curl -sSL -o /tmp/dotnet-install.sh https://dot.net/v1/dotnet-install.sh', Path('/tmp'), log_file)
    _run_command(f'sudo bash /tmp/dotnet-install.sh --channel {channel} --install-dir {_DOTNET_INSTALL_DIR}', Path('/tmp'), log_file)
    _run_command('sudo ln -sf /usr/local/share/dotnet/dotnet /usr/local/bin/dotnet', Path('/'), log_file)
    return '/usr/local/bin/dotnet'


def _detect_dotnet_entrypoint(repo_path: Path, project_slug: str) -> str:
    """Detect the DLL to run (e.g., App.dll, MyProject.dll)."""
    # Look for *.csproj to determine project name
    import glob as _glob
    csprojs = list(repo_path.glob('*.csproj'))
    if len(csprojs) == 1:
        project_name = csprojs[0].stem
    else:
        sln_files = list(repo_path.glob('*.sln'))
        if sln_files:
            # Try to find the main project (has Program.cs or is a web project)
            for csproj in repo_path.glob('**/*.csproj'):
                content = csproj.read_text(errors='replace')
                if 'WebApplication' in content or 'CreateBuilder' in content:
                    project_name = csproj.stem
                    break
            else:
                project_name = project_slug.replace('-', '_')
        else:
            project_name = project_slug.replace('-', '_')
    return f'{project_name}.dll'



def _derive_ef_product_version(migrations_dir: Path, target_framework=None) -> str:
    """ProductVersion to seed __EFMigrationsHistory rows with (informational).

    Uses the snapshot's ProductVersion when present, else derives from the
    project's target framework — never a hardcoded single version.
    """
    snapshot = migrations_dir / 'AppDbContextModelSnapshot.cs'
    if snapshot.exists():
        content = snapshot.read_text(errors='ignore')
        # C# snapshot form: .HasAnnotation("ProductVersion", "9.0.11")
        match = re.search(r'"ProductVersion"\s*,\s*"([^"]+)"', content)
        if not match:
            # XML/other forms: ProductVersion=9.0.11 or ProductVersion>9.0.11<
            match = re.search(r'ProductVersion[=:>]\s*"?([0-9]+\.[^"<\s]+)', content)
        if match:
            return match.group(1)
    ver = _tfm_version(target_framework) if target_framework else None
    # ProductVersion is informational in __EFMigrationsHistory (EF does not
    # validate it); fall back to the TFM-derived version, or a neutral
    # placeholder when the csproj carries no plain netX.Y moniker.
    return f'{ver[0]}.{ver[1]}.0' if ver else '0.0.0'


def _reconcile_ef_migrations(repo_path: Path, db_conn: str, log_file: Path, env: dict | None = None,
                             target_framework: str | None = None) -> None:
    """Reconcile EF migration history with existing database tables.

    If the database has tables but __EFMigrationsHistory is empty, the tables
    were likely created by EnsureCreated() or direct SQL. In that case, we
    need to insert migration records for all existing migrations so EF knows
    they've already been applied, preventing "relation already exists" errors.
    """
    if not db_conn:
        return

    migrations_dir = repo_path / 'Migrations'
    if not migrations_dir.is_dir():
        return

    try:
        # Connect directly to the project's database using psycopg.
        # The connection string from .env may be in .NET format
        # (Host=...;Database=...;) — convert to libpq format if needed.
        import psycopg
        conn_str = db_conn
        if conn_str and not conn_str.startswith('postgres'):
            # Convert .NET-style connection string to libpq format
            # e.g. "Host=localhost;Database=mydb;Username=user;Password=pass"
            # → "host=localhost dbname=mydb user=user password=pass"
            parts = dict(p.split('=', 1) for p in conn_str.split(';') if '=' in p)
            host = parts.get('Host', parts.get('Server', 'localhost'))
            port = parts.get('Port', '5432')
            dbname = parts.get('Database', parts.get('Database', ''))
            user = parts.get('Username', parts.get('User Id', ''))
            password = parts.get('Password', '')
            conn_str = f'host={host} port={port} dbname={dbname} user={user} password={password}'

        conn = psycopg.connect(conn_str, autocommit=True)
        cur = conn.cursor()

        # Check if __EFMigrationsHistory has records
        cur.execute('SELECT COUNT(*) FROM "__EFMigrationsHistory"')
        count = cur.fetchone()[0]

        if count > 0:
            cur.close()
            conn.close()
            return

        # Check if any user tables exist
        cur.execute("""
            SELECT COUNT(*) FROM information_schema.tables
            WHERE table_schema = 'public'
              AND table_name NOT IN ('__EFMigrationsHistory', '__EFMigrationsHistoryLock')
        """)
        table_count = cur.fetchone()[0]

        if table_count == 0:
            cur.close()
            conn.close()
            return

        # Tables exist but no migration history — seed migration records
        migrations = []
        for f in sorted(migrations_dir.glob('*.cs')):
            if 'Designer' in f.name or 'Snapshot' in f.name:
                continue
            migrations.append(f.name.replace('.cs', ''))

        # Determine EF version for the history rows (informational only):
        # snapshot's ProductVersion, else derived from the target framework.
        ef_version = _derive_ef_product_version(migrations_dir, target_framework)

        with log_file.open('a', encoding='utf-8') as handle:
            for migration_id in migrations:
                handle.write(f'Inserting migration record: {migration_id}\n')
                cur.execute(
                    'INSERT INTO "__EFMigrationsHistory" ("MigrationId", "ProductVersion") VALUES (%s, %s) ON CONFLICT DO NOTHING',
                    (migration_id, ef_version)
                )
            handle.write(f'Reconciled {len(migrations)} EF migration records\n')

        cur.close()
        conn.close()

    except Exception as exc:
        with log_file.open('a', encoding='utf-8') as handle:
            handle.write(f'WARNING: Could not reconcile EF migrations: {exc}\n')


def _deploy_dotnet_environment(project: Project, environment: Environment, deployment: Deployment, repo_path: Path, log_file: Path) -> None:
    """Deploy a .NET app to an environment."""
    _ensure_app_port(environment)
    runtime_root = Path(project.workspace_root) / 'runtime' / environment.name
    runtime_root.mkdir(parents=True, exist_ok=True)

    _normalize_ownership(repo_path, log_file)
    _normalize_ownership(runtime_root, log_file)

    env_file = runtime_root / '.env'
    existing_env = _load_env_file(env_file)
    service_name = f"saasclaw-{_slugify_system_name(project.slug)}-{environment.name}"
    publish_dir = runtime_root / 'publish'

    # Ensure .NET SDK (channel + toolchain check follow the csproj's target framework)
    target_framework = _detect_target_framework(repo_path)
    _check_global_json(repo_path, target_framework, log_file)
    dotnet = _ensure_dotnet_sdk(log_file, repo_path=repo_path, target_framework=target_framework)
    ef_tool = "/usr/local/bin/dotnet-ef"

    # Provision PostgreSQL database
    env_suffix = f'_{environment.name}' if environment.name != 'preview' else ''
    default_db_name = f'saasclaw_{project.slug.replace("-", "_")}{env_suffix}'
    default_db_user = f'sc_{project.slug.replace("-", "_")}{env_suffix}'[:32]
    default_db_password = f'saasclaw-{project.slug}{env_suffix}-db'

    db_name = existing_env.get('POSTGRES_DB') or default_db_name
    db_user = existing_env.get('POSTGRES_USER') or default_db_user
    db_password = existing_env.get('POSTGRES_PASSWORD') or default_db_password
    db_host = existing_env.get('POSTGRES_HOST') or '127.0.0.1'
    db_port = existing_env.get('POSTGRES_PORT') or '5432'

    _ensure_postgres_database(db_name, db_user, db_password, log_file)

    # Build both connection string formats
    npgsql_url = f'Host={db_host};Port={db_port};Database={db_name};Username={db_user};Password={db_password}'
    database_url = f'postgresql+psycopg://{db_user}:{db_password}@{db_host}:{db_port}/{db_name}'

    # Build app settings / env vars
    # Also merge repo .env for JWT keys, API keys, etc.
    repo_env_file = repo_path / '.env'
    repo_env = _load_env_file(repo_env_file) if repo_env_file.exists() else {}
    env_values = dict(existing_env)
    env_values.update(repo_env)
    env_values.update({
        'ASPNETCORE_ENVIRONMENT': 'Development' if environment.name == 'preview' else 'Production',
        'ASPNETCORE_URLS': f'http://0.0.0.0:{environment.app_port}',
        'DATABASE_URL': database_url,
        'POSTGRES_DB': db_name,
        'POSTGRES_USER': db_user,
        'POSTGRES_PASSWORD': db_password,
        'POSTGRES_HOST': db_host,
        'POSTGRES_PORT': db_port,
        'ConnectionStrings__DefaultConnection': npgsql_url,
    })

    # Merge user-defined environment variables
    from saasclaw_engine.deployments.models import EnvironmentVariable
    for ev in EnvironmentVariable.objects.filter(environment=environment):
        env_values[ev.key] = ev.value

    _write_text(env_file, _serialize_env_file(env_values))

    # Detect entrypoint
    entrypoint_dll = _detect_dotnet_entrypoint(repo_path, project.slug)

    with log_file.open('a', encoding='utf-8') as handle:
        handle.write(f'.NET runtime root: {runtime_root}\n')
        handle.write(f'.NET target framework: {target_framework or "(csproj default — no plain netX.Y moniker)"}\n')
        handle.write(f'.NET env file: {env_file}\n')
        handle.write(f'.NET publish dir: {publish_dir}\n')
        handle.write(f'.NET entrypoint: {entrypoint_dll}\n')
        handle.write(f'.NET app port: {environment.app_port}\n')
        handle.write(f'.NET service name: {service_name}\n')

    # Build frontend before dotnet publish (so published output includes static assets)
    frontend_dir = repo_path / 'frontend'
    frontend_pkg = frontend_dir / 'package.json'
    vite_config = frontend_dir / 'vite.config.js'
    has_frontend = False
    vite_outputs_wwwroot = False
    if frontend_dir.is_dir() and frontend_pkg.is_file():
        if vite_config.is_file():
            vc_content = vite_config.read_text()
            if '../wwwroot' in vc_content or 'wwwroot' in vc_content:
                vite_outputs_wwwroot = True
        npm_cache = '/tmp/npm_cache'
        os.makedirs(npm_cache, exist_ok=True)
        _run_command(f'npm install --cache {npm_cache}', str(frontend_dir), log_file)
        if vite_outputs_wwwroot:
            _run_command(f'npx vite build', str(frontend_dir), log_file)
            has_frontend = True

    # Clean stale obj/Release to avoid dotnet publish stale asset errors
    import shutil
    obj_release = repo_path / 'obj' / 'Release'
    if obj_release.is_dir():
        shutil.rmtree(obj_release, ignore_errors=True)

    # Restore and publish (publish uses the framework derived from the csproj)
    _run_command(f'{dotnet} restore', repo_path, log_file)
    publish_dir.mkdir(parents=True, exist_ok=True)
    _run_command(_build_publish_command(dotnet, publish_dir, target_framework), repo_path, log_file)

    # Run EF Core migrations if Migrations directory exists or if no EnsureCreated seed
    migrations_dir = repo_path / 'Migrations'
    db_conn = env_values.get('ConnectionStrings__DefaultConnection', '')
    ef_env = {"DOTNET_ROOT": _DOTNET_INSTALL_DIR}
    if db_conn:
        ef_env["DOTNET_CONNECTION_STRING"] = db_conn
        ef_env["ConnectionStrings__DefaultConnection"] = db_conn

    if not migrations_dir.is_dir():
        # Generate initial migration
        try:
            _run_command(
                f'{ef_tool} migrations add InitialCreate --output-dir Migrations --context AppDbContext --project {repo_path}',
                repo_path, log_file, env=ef_env,
            )
            _run_command(f'sudo -u saasclaw git -c user.email="deploy@saasclaw.ai" -c user.name="deploy" add Migrations/ {migrations_dir}/*.cs', repo_path, log_file)
            _run_command(f'sudo -u saasclaw git -c user.email="deploy@saasclaw.ai" -c user.name="deploy" commit -m "auto: add EF migrations"', repo_path, log_file)
            _run_command(f'sudo GIT_SSH_COMMAND="ssh -i /home/nmoore/.ssh/id_ed25519_github_personal" -u saasclaw git push origin main', repo_path, log_file)
        except RuntimeError as e:
            log_file.write(f'WARNING: Could not generate initial EF migration: {e}\n')
            log_file.flush()
    else:
        # Check if there are pending model changes needing a new migration
        # Use a unique name to avoid collision with existing migrations
        import time
        migration_name = f"AutoMigrate{int(time.time())}"
        try:
            _run_command(
                f'{ef_tool} migrations add {migration_name} --output-dir Migrations --context AppDbContext --project {repo_path}',
                repo_path, log_file, env=ef_env,
            )
            _run_command(f'sudo -u saasclaw git -c user.email="deploy@saasclaw.ai" -c user.name="deploy" add Migrations/', repo_path, log_file)
            _run_command(f'sudo -u saasclaw git -c user.email="deploy@saasclaw.ai" -c user.name="deploy" commit -m "auto: update EF migrations"', repo_path, log_file)
            _run_command(f'sudo GIT_SSH_COMMAND="ssh -i /home/nmoore/.ssh/id_ed25519_github_personal" -u saasclaw git push origin main', repo_path, log_file)
        except RuntimeError:
            pass  # No model changes — expected on most deploys

    # Apply all pending migrations (run from repo_path where .csproj lives)
    #
    # Edge case: if tables already exist (e.g. from EnsureCreated) but
    # __EFMigrationsHistory is empty, we need to mark existing migrations
    # as already applied before running database update, otherwise EF tries
    # to re-create tables and fails with "relation already exists".
    _reconcile_ef_migrations(repo_path, db_conn, log_file, env=ef_env, target_framework=target_framework)

    _run_command(
        f'{ef_tool} database update --context AppDbContext --project {repo_path}',
        publish_dir, log_file, env=ef_env,
    )

    # Normalize ownership of published output
    _normalize_ownership(publish_dir, log_file)

    # Write env file next to published dll so systemd can pick it up
    _write_text(publish_dir / '.env', _serialize_env_file(env_values))

    # Determine nginx config based on frontend setup
    frontend_web_root = None
    static_root = publish_dir / 'wwwroot'
    if has_frontend and not vite_outputs_wwwroot:
        # Vite outputs to frontend/dist — nginx serves static files
        frontend_dist = frontend_dir / 'dist'
        if frontend_dist.is_dir():
            frontend_web_root = str(frontend_dist)

    # Systemd service (always updated)
    _ensure_systemd_service(
        service_name=service_name,
        cwd=str(publish_dir),
        env_file=str(publish_dir / '.env'),
        exec_start=f'/usr/local/bin/dotnet {entrypoint_dll} --urls http://0.0.0.0:{environment.app_port}',
        description=f'SaaSClaw .NET app for {service_name}',
        environment_lines=[f'Environment=DOTNET_ROOT={_DOTNET_INSTALL_DIR}'],
    )

    # Nginx proxy (SPA via nginx, or standard if dotnet serves static files)
    if has_frontend and frontend_web_root:
        _ensure_nginx_spa_proxy(service_name, environment.domain, environment.app_port, frontend_web_root, str(static_root) if static_root.is_dir() else None, log_file, include_predator=getattr(project, "require_gateway", False))
    else:
        _ensure_nginx_proxy(service_name, environment.domain, environment.app_port, log_file=log_file, include_predator=getattr(project, "require_gateway", False))

    # Start service
    _restart_service(service_name, log_file)

    # Healthcheck
    healthcheck_path = '/health'
    health_url = f'https://{environment.domain}{healthcheck_path}'
    _wait_for_http_healthcheck(health_url, log_file)

    environment.deploy_path = str(runtime_root)
    environment.save(update_fields=['deploy_path', 'updated_at'])
