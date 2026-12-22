# mcpm — Minecraft Mod Package Manager & Launcher

A modern, cross-platform **Minecraft Mod Package Manager & Launcher** built in Python 3.12+.

`mcpm` brings declarative manifests (`modlist.toml`), deterministic lockfiles (`mods.lock`), `resolvelib`-backed dependency resolution, remote `.jar` inspection, multi-source deduplication, automatic mod loader setup, and headless game launching to the command line—designed on a UI-agnostic core engine ready for the upcoming FastAPI + Tauri v2 / Vue 3 desktop GUI.

---

## Features (Current Headless CLI)

- **Declarative Manifests & Deterministic Lockfiles**: Manage mods in human-editable `modlist.toml` (edits preserve comments via `tomlkit`) and lock exact versions, download URLs, mirrors, and SHA-512 / SHA-1 / Murmur2 hashes in `mods.lock`.
- **Constraint Solver (`resolvelib`)**: Resolves transitive dependency graphs across Minecraft versions and mod loaders (`fabric`, `neoforge`, `forge`, `quilt`), supporting SemVer/Fabric ranges (`^`, `~`, `>= <`, `||`, `1.2.*`), Maven/Forge ranges (`[1.0,2.0)`), diamond dependency backtracking, and incompatibility backtracking.
- **Multi-Source Aggregation & Deduplication**: Unified async provider interface for **Modrinth**, **CurseForge**, **GitHub Releases**, and **Direct URLs**. Deduplicates identical mods across platforms via hashes and runtime `mod_id`s, discovers cross-platform mirror `fallback_urls`, and rewrites dependency edges automatically.
- **Deep `.jar` Inspection (HTTP Range Requests)**: Inspects remote `.jar` Central Directories via HTTP `Range` (`206 Partial Content`) without downloading full archives, parsing `fabric.mod.json`, `quilt.mod.json`, `META-INF/neoforge.mods.toml`, `META-INF/mods.toml`, `META-INF/jarjar/metadata.json`, and embedded `META-INF/jars/` libraries. Automatically catches undeclared dependencies, Jar-in-Jar satisfaction, mis-tagged MC versions, and versioned `breaks` conflicts.
- **Content-Addressable Cache & Verification**: Streams downloads concurrently with `httpx`, verifies hashes on the fly, caches blobs by digest, and hardlinks (with copy fallback) into instance `mods/` folders.
- **Mod Loader Management**: Discovers, validates (against JAR `loader_constraint`s), locks, downloads, and idempotently installs Fabric, Quilt, NeoForge, and Forge for both shared client runtimes and self-contained dedicated servers.
- **Headless Game Launching & Secure Auth**: Launches client instances (isolated `--gameDir` + shared runtime assets/libraries via `minecraft-launcher-lib`) and dedicated servers directly from the CLI. Stores Microsoft OAuth tokens in the OS-encrypted keyring (Windows Credential Manager, macOS Keychain, Linux SecretService) and redacts `--accessToken` in `--dry-run` output.

---

## Installation

Requires **Python 3.12+**.

```bash
git clone https://github.com/HantangLiu123/mc-package-manager.git
cd mc-package-manager

python -m venv .venv
```

Activate the virtual environment:

- **Windows (PowerShell)**:
  ```powershell
  .\.venv\Scripts\Activate.ps1
  ```
- **macOS / Linux**:
  ```bash
  source .venv/bin/activate
  ```

Install `mcpm` with CLI (and optional dev) dependencies:

```bash
pip install -e ".[cli,dev]"
```

Verify the installation:

```bash
mcpm --help
```

---

## Quick Start

### 1. Create and populate a client modpack

```bash
mkdir my-fabric-pack && cd my-fabric-pack

# Initialize modlist.toml for Minecraft 1.21.4 (Fabric)
mcpm init --mc 1.21.4 --loader fabric

# Search across Modrinth (and CurseForge/GitHub if configured)
mcpm search sodium --mc 1.21.4 --loader fabric

# Add mods, resolve transitive dependencies, lock mods.lock, install loader + mods
mcpm add sodium lithium iris

# Inspect declared & transitive locked mods
mcpm list
```

### 2. Sign in and launch headlessly

```bash
# Option A: Real Microsoft account (opens browser login; no email/username passed to CLI)
mcpm auth login --client-id <YOUR_AZURE_CLIENT_ID>

# Option B: Offline/dev profile (any in-game player name, e.g. Steve — NOT your Microsoft email)
mcpm auth login --offline Steve

# Preview the exact launch command without starting Java (--accessToken is redacted)
mcpm launch --ram 4096 --dry-run

# Sync loader + mods and launch Minecraft
mcpm launch --ram 4096
```

See [Authentication](#authentication) below for details on Microsoft OAuth vs. offline player names and credential storage.

### 3. Reproducible multiplayer / server syncing

Share `modlist.toml` and `mods.lock` in Git or with friends:

```bash
# Strict frozen install (fails if mods.lock is missing or out of sync with modlist.toml)
mcpm install --frozen

# Export/install only server-compatible mods + server loader into a server folder
mcpm install --side server
mcpm launch --side server --ram 4096 --nogui
```

---

## Configuration Files

### `modlist.toml`

Declarative modpack specification managed by `mcpm` (user comments are preserved across `mcpm add`):

```toml
schema_version = 1

[instance]
name = "my-fabric-pack"
minecraft_version = "1.21.4"
loader = "fabric"
# loader_version = "0.16.10"   # Optional: omit to resolve latest compatible version
side = "client"                # "client" | "server" | "both"
# manage_loader = false        # Optional: disable automatic loader install (e.g. Prism users)

[sources]
order = ["modrinth", "curseforge", "github"]
allow_channels = ["release"]   # "release" | "beta" | "alpha"

[mods]
# Inline table format
sodium = { source = "modrinth", id = "AANobbMI", slug = "sodium", version = "^0.6.0" }
# Concise shorthand formats also supported:
lithium = "modrinth:lithium"
jei = "curseforge:jei"
dev-mod = "github:Owner/Repo"
custom = "https://example.com/custom-mod-1.0.0.jar"

[overrides]
# Optional forced version constraints by mod name or runtime mod_id
# fabric-api = ">=0.110.0"
```

### `mods.lock`

Deterministically sorted lockfile generated by `mcpm` containing:
- `manifest_hash` (canonical SHA-256 of `modlist.toml` for drift detection)
- Target `minecraft_version`, `loader`, `loader_version`, `side`, and `[loader_artifact]` (URL, profile ID, checksums)
- `[[packages]]` entries with exact `version`, `filename`, `url`, `fallback_urls`, `hashes` (`sha512`, `sha256`, `sha1`, `murmur2`), `environment`, `mod_ids`, `provides`, `embedded_mods`, `dependencies`, and cross-platform `alternate_refs`.

---

## CLI Command Reference

### Project & Mod Management

| Command | Description | Key Options |
| --- | --- | --- |
| `mcpm init` | Create a new `modlist.toml` | `--dir/-d`, `--name/-n`, `--mc/-m`, `--loader/-l`, `--loader-version`, `--side`, `--manage-loader/--no-manage-loader`, `--force/-f` |
| `mcpm add <mods...>` | Add mod(s) (`slug`, `modrinth:slug@ver`, `curseforge:id`, `github:owner/repo`, or `https://...jar`), resolve, lock, and install | `--dir/-d`, `--version/-v`, `--source/-s`, `--side`, `--pinned`, `--no-lock`, `--no-install`, `--mods-only`, `--game-dir`, `--java`, `--inspect auto\|always\|never`, `--verbose` |
| `mcpm install` | Install loader + verified mods from `mods.lock` (resolving first if needed) | `--dir/-d`, `--mods-dir`, `--side`, `--frozen`, `--resolve`, `--sync/--no-sync`, `--mods-only`, `--game-dir`, `--java`, `--inspect`, `--verbose` |
| `mcpm update [mods...]` | Upgrade all unpinned mods (or specific named mods), show Rich diff table, and install | `--dir/-d`, `--mods-dir`, `--no-install`, `--sync/--no-sync`, `--mods-only`, `--game-dir`, `--java`, `--inspect`, `--verbose` |
| `mcpm search <query>` | Search and deduplicate mods across configured sources | `--mc/-m`, `--loader/-l`, `--source/-s`, `--limit`, `--no-dedup` |
| `mcpm list` | Display declared and transitive mods with locked versions & mirrors | `--dir/-d` |
| `mcpm inspect <target>` | Deep-inspect a local `.jar`, remote URL, or `source:slug` via HTTP Range requests | `--mc/-m`, `--loader/-l`, `--verbose` |

### Mod Loader Management (`mcpm loader`)

| Command | Description | Key Options |
| --- | --- | --- |
| `mcpm loader list` | List available loader versions for a Minecraft version | `--mc/-m`, `--loader/-l`, `--dir/-d`, `--all`, `--limit` |
| `mcpm loader download` | Pure-Python download + checksum verification of loader artifact/installer (no Java required) | `--dir/-d`, `--out/-o`, `--mc/-m`, `--loader/-l`, `--version/-v`, `--side`, `--verbose` |
| `mcpm loader install` | Idempotently install or repair the loader runtime without touching `mods/` | `--dir/-d`, `--game-dir`, `--mc/-m`, `--loader/-l`, `--version/-v`, `--side`, `--java`, `--force/-f`, `--verbose` |

> **Client vs. Server Loader Layout**:
> - **Client**: Loader profiles, libraries, and vanilla assets are installed once into a shared runtime directory (`%LOCALAPPDATA%\mcpm\runtime` on Windows, `~/.local/share/mcpm/runtime` on Linux/macOS), while each modpack keeps its own isolated `mods/`, `config/`, and `saves/`.
> - **Server**: Installed directly into the project directory (Fabric's runnable server `.jar` requires no Java to download; Quilt/Forge/NeoForge run their verified installers via Java).
> - **External Launchers / CI**: Pass `--mods-only` (or set `manage_loader = false` in `modlist.toml`) to manage only `mods/`.

### Authentication & Launching (`mcpm auth` & `mcpm launch`)

| Command | Description | Key Options |
| --- | --- | --- |
| `mcpm auth login` | Sign in with Microsoft OAuth PKCE (browser) or save an offline in-game player profile | `--offline <player_name>`, `--client-id`, `--redirect-uri`, `--callback`, `--no-browser` |
| `mcpm auth status` | Show active Minecraft player name, UUID, token storage backend, and token status | — |
| `mcpm auth logout` | Delete stored tokens from OS keyring and remove `auth.json` | — |
| `mcpm launch` | Sync loader + mods (unless `--skip-install`) and launch Minecraft client or server | `--dir/-d`, `--game-dir`, `--mods-dir`, `--side`, `--offline <player_name>`, `--java`, `--ram <mb>`, `--min-ram <mb>`, `--jvm-arg`, `--server-address <host[:port]>`, `--world <name>`, `--nogui/--gui`, `--skip-install`, `--dry-run`, `--verbose` |

---

## Authentication

`mcpm` supports two sign-in modes. In **neither** mode do you type your Microsoft email address or Xbox Gamertag as a CLI argument:

### Option A: Microsoft Account (Online Multiplayer)

Use this mode to join official `online-mode=true` Minecraft servers with an account that owns Minecraft: Java Edition.

1. Run:
   ```bash
   mcpm auth login --client-id <YOUR_AZURE_CLIENT_ID>
   # Or set MCPM_MS_CLIENT_ID once in your environment and run:
   mcpm auth login
   ```
   *(Microsoft requires third-party Minecraft launchers to authenticate through a registered Azure/Entra ID application with Minecraft Services access.)*
2. `mcpm` prints and opens Microsoft's official OAuth PKCE sign-in page in your browser. **Sign in inside the browser using your Microsoft account email and password/passkey.**
3. After Microsoft redirects to your callback URI (default `http://localhost:8080/callback`), paste the full redirect URL (or authorization code) back into the terminal prompt.
4. `mcpm` completes the Xbox Live → XSTS → Minecraft Services handshake and **automatically fetches your Minecraft Java in-game player name and UUID** (note that your Minecraft Java player name may differ from your Xbox Gamertag).

### Option B: Offline / Dev Mode (`--offline <player_name>`)

Use this mode for singleplayer testing or `online-mode=false` LAN/development servers—no Microsoft account or Azure client ID is required:

```bash
# Save an offline profile persistently
mcpm auth login --offline Steve

# Or pass a one-shot offline player name for a single launch without overwriting your saved account
mcpm launch --offline DevPlayer
```

- `<player_name>` is simply the **in-game Minecraft player name** you want to appear as (typically 3–16 alphanumeric/underscore characters like `Steve` or `DevPlayer`)—**not** your Microsoft email address.
- Offline profiles generate a deterministic Minecraft offline UUIDv3 and cannot connect to official online-mode multiplayer servers.

### Credential Storage & Security

- Your Microsoft email and password are **never** handled or stored by `mcpm`.
- For Microsoft accounts, `access_token` and `refresh_token` are stored encrypted in your **OS credential store** (`Windows Credential Manager` via DPAPI, `macOS Keychain`, or `Linux SecretService` / `KWallet`), with automatic chunking for long tokens on Windows.
- `auth.json` stores only non-sensitive profile metadata (`username`, `uuid`, `account_type`, `token_storage`, `expires_at`). On headless Linux systems without a keyring daemon, plaintext file fallback is disabled by default unless you explicitly set `MCPM_ALLOW_PLAINTEXT_AUTH=1`.
- `mcpm launch --dry-run` automatically redacts `--accessToken` as `<REDACTED>` so live tokens are never leaked in terminal output.

---

## Environment Variables

| Variable | Purpose |
| --- | --- |
| `CURSEFORGE_API_KEY` | Enables the CurseForge Core API v1 provider automatically |
| `GITHUB_TOKEN` | Optional GitHub token for higher GitHub Releases API rate limits |
| `MCPM_CACHE_DIR` | Override the local content-addressable `BlobCache` directory |
| `MCPM_RUNTIME_DIR` | Override the shared Minecraft client runtime directory |
| `MCPM_AUTH_FILE` | Override the non-sensitive `auth.json` metadata path |
| `MCPM_MS_CLIENT_ID` | Azure App client ID for Microsoft OAuth PKCE login & auto-refresh |
| `MCPM_MS_CLIENT_SECRET` | Optional Azure App client secret (if your app requires one) |
| `MCPM_MS_REDIRECT_URI` | OAuth redirect URI (defaults to `http://localhost:8080/callback`) |
| `MCPM_ALLOW_PLAINTEXT_AUTH` | Set to `1` on headless systems without an OS keyring to opt into local file token storage |
| `JAVA_HOME` | Checked before `PATH` when locating the Java executable |

---

## Project Architecture

```text
mc-package-manager/
├── pyproject.toml
├── src/mcpm/
│   ├── core/                # UI-agnostic pure engine (no CLI/FastAPI imports)
│   │   ├── models/          # Pydantic v2 schemas (manifest, lockfile, packages, hashes)
│   │   ├── sources/         # PackageSource ABC, SourceRegistry, Modrinth, CurseForge, GitHub, Direct
│   │   ├── dedup.py         # Cross-platform hash/mod_id deduplication & mirror enrichment
│   │   ├── inspector/       # Remote HTTP Range ZIP reader & Fabric/Quilt/Forge/NeoForge parsers
│   │   ├── solver/          # SemVer/Fabric/Maven version matcher & resolvelib solver
│   │   ├── downloader/      # Content-addressable BlobCache, Murmur2 hasher, async DownloadManager
│   │   ├── loaders/         # Fabric/Quilt/NeoForge/Forge providers & client/server LoaderInstaller
│   │   ├── launcher/        # OS-keyring AuthManager & headless client/server GameLauncher
│   │   ├── storage.py       # Comment-preserving modlist.toml & deterministic mods.lock I/O
│   │   ├── events.py        # Async ProgressEvent / EventSink protocol
│   │   └── exceptions.py    # Domain exception hierarchy
│   ├── cli/                 # Typer + Rich CLI consuming mcpm.core
│   └── server/              # FastAPI local bridge (Phase 4)
└── tests/                   # pytest + pytest-asyncio + respx test suite
```

---

## Development & Testing

```bash
# Run test suite
pytest -v

# Lint
ruff check src tests

# Strict type checking (with Pydantic mypy plugin)
mypy src tests
```

---

## Roadmap

- [x] **Phase 1**: Core Pydantic models, Modrinth provider, `resolvelib` solver, `modlist.toml`/`mods.lock` storage, `BlobCache` + async downloader, Typer/Rich CLI
- [x] **Phase 2**: CurseForge (API v1 + Murmur2), GitHub Releases, Direct URLs, cross-platform deduplication & mirror fallback
- [x] **Phase 3**: Remote HTTP Range `.jar` inspection (`fabric.mod.json`, `quilt.mod.json`, `mods.toml`, `neoforge.mods.toml`, `META-INF/jars/`) and upgraded solver
- [x] **Phase 3.5**: Mod loader management (Fabric, Quilt, NeoForge, Forge) & headless CLI launching with OS-keyring OAuth storage
- [ ] **Phase 4**: FastAPI local HTTP/WebSocket bridge + Tauri v2 & Vue 3 desktop GUI
