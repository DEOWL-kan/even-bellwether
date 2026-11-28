"""Configuration, Gate service flags, and anchored read-only Telegram deployment identity verification."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .errors import AppError

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_DEPLOY_DIR = Path(__file__).resolve().parents[1]
DEFAULT_WIDTH_TABLE = REPO_ROOT / "shared" / "g2-width-table.json"
PINNED_IDENTITY_FILENAME = "deployment-identity.json"
PINNED_BOT_REGISTRY_FILENAME = "telegram-bots.json"
# CRITICAL: Keep anchored paths UNRESOLVED so symlink checks inspect the exact anchored entry!
ANCHORED_IDENTITY_PATH = APP_DEPLOY_DIR / PINNED_IDENTITY_FILENAME
ANCHORED_BOT_REGISTRY_PATH = APP_DEPLOY_DIR / PINNED_BOT_REGISTRY_FILENAME

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_PLACEHOLDER_TOKEN_PREFIXES = (
    "replace-with",
    "changeme",
    "placeholder",
    "your-token",
    "your_token",
    "example-token",
    "example_token",
    "<",
)


def _parse_bool(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _parse_csv(val: str | None) -> tuple[str, ...]:
    if not val:
        return ()
    return tuple(x.strip() for x in val.split(",") if x.strip())


def _is_placeholder_token(token: str) -> bool:
    low = token.strip().lower()
    if not low:
        return True
    if any(low.startswith(p) for p in _PLACEHOLDER_TOKEN_PREFIXES):
        return True
    if low in ("secret-token-123456", "0000000000000000", "xxxxxxxxxxxxxxxx"):
        return True
    return False


def _read_anchored_readonly_bytes(path: Path, label: str) -> bytes:
    """Strictly read an anchored regular read-only file without following symlinks or escaping parent dir."""
    if path.is_symlink():
        raise AppError(409, "TELEGRAM_BOT_MISMATCH", f"Anchored {label} must not be a symlink.")
    try:
        lst = os.lstat(path)
    except OSError as exc:
        raise AppError(409, "TELEGRAM_BOT_MISMATCH", f"Anchored {label} is missing or unreadable.") from exc
    if not stat.S_ISREG(lst.st_mode):
        raise AppError(409, "TELEGRAM_BOT_MISMATCH", f"Anchored {label} must be a regular file.")
    if (lst.st_mode & 0o222) != 0:
        raise AppError(409, "TELEGRAM_BOT_MISMATCH", f"Anchored {label} must be read-only (no write permission bits).")

    # Verify the resolved target stays strictly inside the anchored parent directory
    expected_parent = path.parent.resolve()
    resolved = path.resolve()
    if resolved.parent != expected_parent or resolved.name != path.name:
        raise AppError(409, "TELEGRAM_BOT_MISMATCH", f"Anchored {label} escapes its anchored deployment directory.")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise AppError(409, "TELEGRAM_BOT_MISMATCH", f"Anchored {label} failed O_NOFOLLOW open.") from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_mode & 0o222) != 0:
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", f"Anchored {label} must remain a read-only regular file.")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class BoundCredentials:
    execution_mode: str
    api_key: str
    api_secret: str

    @property
    def credential_gen(self) -> str:
        raw = f"{self.execution_mode}|{self.api_key}|{self.api_secret}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]


@dataclass(frozen=True)
class Settings:
    bellwether_token: str
    allowed_origins: tuple[str, ...]
    data_dir: Path
    width_table_path: Path = DEFAULT_WIDTH_TABLE
    execution_mode: str = "offline_fixture"  # offline_fixture | paper | testnet
    market_mode: str = "fixture"  # fixture | live
    session_nonce: str = "dev-session-nonce"
    # Master switch + 5 per-service switches (ALL default False under Gate1)
    live_external_calls_enabled: bool = False
    live_openai_enabled: bool = False
    live_binance_public_enabled: bool = False
    live_binance_testnet_enabled: bool = False
    live_telegram_enabled: bool = False
    live_notion_enabled: bool = False
    # Provider secrets (server-side only)
    openai_api_key: str = ""
    openai_research_model: str = "gpt-4.1-mini"
    openai_intent_model: str = "gpt-4.1-mini"
    openai_stt_model: str = "gpt-4o-mini-transcribe"
    binance_testnet_api_key: str = ""
    binance_testnet_api_secret: str = ""
    telegram_bot_token: str = ""
    telegram_allowed_chat_ids: tuple[str, ...] = ()
    telegram_allowed_user_ids: tuple[str, ...] = ()
    notion_api_key: str = ""
    notion_database_id: str = ""
    # Runtime timing knobs
    binance_recv_window_ms: int = 5000
    worker_interval_sec: float = 1.0
    # Anchored deployment identity paths (ONLY loaded when live_telegram_enabled=True)
    # In from_env(), these are strictly anchored to app-adjacent files and NEVER replaced by env vars.
    deployment_identity_path: Path | None = ANCHORED_IDENTITY_PATH
    bot_registry_path: Path | None = ANCHORED_BOT_REGISTRY_PATH
    # Runtime env override attempts checked for conflict against anchored identity/registry
    env_deployment_role_override: str | None = None
    env_bot_registry_override: str | None = None
    env_bot_registry_overrides: tuple[str, ...] = ()
    env_identity_path_override: str | None = None

    def validate(self) -> None:
        tok = self.bellwether_token.strip()
        if len(tok) < 16 or _is_placeholder_token(tok):
            raise AppError(
                500,
                "INTERNAL_ERROR",
                "BELLWETHER_TOKEN must be a non-placeholder secret of at least 16 non-whitespace characters.",
            )
        if self.execution_mode not in ("offline_fixture", "paper", "testnet"):
            raise AppError(500, "INTERNAL_ERROR", f"Invalid execution_mode: {self.execution_mode}")
        if self.market_mode not in ("fixture", "live"):
            raise AppError(500, "INTERNAL_ERROR", f"Invalid market_mode: {self.market_mode}")
        if self.binance_recv_window_ms < 0:
            raise AppError(500, "INTERNAL_ERROR", "binance_recv_window_ms must be non-negative.")
        if (
            self.execution_mode == "testnet"
            and (self.live_external_calls_enabled or self.live_binance_testnet_enabled)
            and (self.market_mode != "live" or not self.live_binance_public_enabled)
        ):
            raise AppError(
                500,
                "INTERNAL_ERROR",
                "Testnet execution requires market_mode='live' and live_binance_public_enabled=True so risk checks never run on fixture quotes.",
            )

    def snapshot_bound_credentials(self) -> BoundCredentials:
        return BoundCredentials(
            execution_mode=self.execution_mode,
            api_key=self.binance_testnet_api_key,
            api_secret=self.binance_testnet_api_secret,
        )

    def load_pinned_telegram_identity(self) -> tuple[str, int, dict]:
        """Load & strictly verify app-anchored read-only deployment-identity.json + telegram-bots.json.
        MUST ONLY be called when live_telegram_enabled is True.
        """
        if not self.live_telegram_enabled:
            raise AppError(500, "INTERNAL_ERROR", "Telegram identity verification called while Telegram is disabled.")
        if not self.deployment_identity_path:
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "Missing anchored deployment-identity.json path.")
        if not self.bot_registry_path:
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "Missing anchored telegram-bots.json path.")

        # Reject any runtime env attempt to swap the anchored trust root (checking EVERY provided env var!)
        if self.env_identity_path_override:
            cand = Path(self.env_identity_path_override)
            if cand.is_symlink() or cand.resolve() != self.deployment_identity_path.resolve():
                raise AppError(409, "TELEGRAM_BOT_MISMATCH", "Runtime env cannot redirect anchored deployment-identity.json.")

        reg_attempts: list[str] = []
        if self.env_bot_registry_override:
            reg_attempts.append(self.env_bot_registry_override)
        for item in self.env_bot_registry_overrides:
            if item and item not in reg_attempts:
                reg_attempts.append(item)
        for raw_cand in reg_attempts:
            cand = Path(raw_cand)
            if cand.is_symlink() or cand.resolve() != self.bot_registry_path.resolve():
                raise AppError(409, "TELEGRAM_BOT_MISMATCH", "Runtime env cannot redirect anchored telegram-bots.json.")

        ident_bytes = _read_anchored_readonly_bytes(self.deployment_identity_path, "deployment-identity.json")
        reg_bytes = _read_anchored_readonly_bytes(self.bot_registry_path, "telegram-bots.json")

        try:
            ident = json.loads(ident_bytes.decode("utf-8"))
        except Exception as exc:
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "Malformed deployment-identity.json.") from exc
        if not isinstance(ident, dict):
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "deployment-identity.json must be a JSON object.")

        pinned_role = ident.get("deployment_role")
        expected_reg_sha = ident.get("bot_registry_sha256")
        if pinned_role not in ("local", "public"):
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "Invalid deployment_role in deployment-identity.json.")
        if not isinstance(expected_reg_sha, str) or not _SHA256_HEX_RE.match(expected_reg_sha):
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "Invalid bot_registry_sha256 in deployment-identity.json.")

        if self.env_deployment_role_override and self.env_deployment_role_override != pinned_role:
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "Runtime role env conflicts with anchored deployment-identity.json.")

        actual_sha = hashlib.sha256(reg_bytes).hexdigest()
        if actual_sha != expected_reg_sha:
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "telegram-bots.json SHA-256 does not match anchored deployment-identity.json.")

        try:
            registry = json.loads(reg_bytes.decode("utf-8"))
        except Exception as exc:
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "Malformed telegram-bots.json.") from exc
        if not isinstance(registry, dict):
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "telegram-bots.json must be a JSON object.")
        if set(registry.keys()) - {"local", "public"}:
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "Unexpected top-level role keys in telegram-bots.json.")

        validated_ids: dict[str, int] = {}
        for role_name in ("local", "public"):
            if role_name not in registry:
                continue
            entry = registry[role_name]
            if not isinstance(entry, dict):
                raise AppError(409, "TELEGRAM_BOT_MISMATCH", f"Role '{role_name}' entry must be an object.")
            bid = entry.get("approved_bot_id")
            if type(bid) is not int or bid <= 0:
                raise AppError(409, "TELEGRAM_BOT_MISMATCH", f"Role '{role_name}' requires positive integer approved_bot_id.")
            validated_ids[role_name] = bid

        if "local" in validated_ids and "public" in validated_ids and validated_ids["local"] == validated_ids["public"]:
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", "local and public approved_bot_id must be strictly distinct.")
        if pinned_role not in validated_ids:
            raise AppError(409, "TELEGRAM_BOT_MISMATCH", f"Missing valid approved_bot_id for role={pinned_role}.")
        return pinned_role, validated_ids[pinned_role], registry

    @staticmethod
    def _load_dotenv_if_present() -> None:
        if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("BELLWETHER_SKIP_DOTENV"):
            return
        env_file = REPO_ROOT / "backend" / ".env"
        if not env_file.is_file() or env_file.is_symlink():
            return
        for raw_line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key and key not in os.environ:
                os.environ[key] = val

    @classmethod
    def from_env(cls) -> "Settings":
        cls._load_dotenv_if_present()
        data_dir = Path(os.environ.get("BELLWETHER_DATA_DIR", str(REPO_ROOT / "backend" / "data"))).resolve()
        origins = _parse_csv(os.environ.get("BELLWETHER_ALLOWED_ORIGINS", "http://127.0.0.1:5173,http://localhost:5173"))
        # Runtime env CANNOT replace anchored trust root; record ALL provided override vars for strict rejection.
        env_ident_attempt = os.environ.get("BELLWETHER_PINNED_IDENTITY_PATH")
        reg_attempts = tuple(
            v
            for v in (
                os.environ.get("BELLWETHER_BOT_REGISTRY_PATH"),
                os.environ.get("BELLWETHER_PINNED_BOT_REGISTRY_PATH"),
            )
            if v is not None and v.strip() != ""
        )
        s = cls(
            bellwether_token=os.environ.get("BELLWETHER_TOKEN", ""),
            allowed_origins=origins,
            data_dir=data_dir,
            width_table_path=Path(os.environ.get("BELLWETHER_WIDTH_TABLE_PATH", str(DEFAULT_WIDTH_TABLE))).resolve(),
            execution_mode=os.environ.get("BELLWETHER_EXECUTION_MODE", "offline_fixture"),
            market_mode=os.environ.get("BELLWETHER_MARKET_MODE", "fixture"),
            session_nonce=os.environ.get("BELLWETHER_SESSION_NONCE", "dev-session-nonce"),
            live_external_calls_enabled=_parse_bool(os.environ.get("LIVE_EXTERNAL_CALLS_ENABLED"), False),
            live_openai_enabled=_parse_bool(os.environ.get("LIVE_OPENAI_ENABLED"), False),
            live_binance_public_enabled=_parse_bool(os.environ.get("LIVE_BINANCE_PUBLIC_ENABLED"), False),
            live_binance_testnet_enabled=_parse_bool(os.environ.get("LIVE_BINANCE_TESTNET_ENABLED"), False),
            live_telegram_enabled=_parse_bool(os.environ.get("LIVE_TELEGRAM_ENABLED"), False),
            live_notion_enabled=_parse_bool(os.environ.get("LIVE_NOTION_ENABLED"), False),
            openai_api_key=os.environ.get("OPENAI_API_KEY", ""),
            openai_research_model=os.environ.get("OPENAI_RESEARCH_MODEL", "gpt-4.1-mini").strip() or "gpt-4.1-mini",
            openai_intent_model=os.environ.get("OPENAI_INTENT_MODEL", "gpt-4.1-mini").strip() or "gpt-4.1-mini",
            openai_stt_model=os.environ.get("OPENAI_STT_MODEL", "gpt-4o-mini-transcribe").strip() or "gpt-4o-mini-transcribe",
            binance_testnet_api_key=os.environ.get("BINANCE_TESTNET_API_KEY", ""),
            binance_testnet_api_secret=os.environ.get("BINANCE_TESTNET_API_SECRET", ""),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
            telegram_allowed_chat_ids=_parse_csv(os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS")),
            telegram_allowed_user_ids=_parse_csv(os.environ.get("TELEGRAM_ALLOWED_USER_IDS")),
            notion_api_key=os.environ.get("NOTION_API_KEY", ""),
            notion_database_id=os.environ.get("NOTION_DATABASE_ID", ""),
            binance_recv_window_ms=int(os.environ.get("BINANCE_RECV_WINDOW_MS", "5000")),
            worker_interval_sec=float(os.environ.get("BELLWETHER_WORKER_INTERVAL_SEC", "1.0")),
            deployment_identity_path=ANCHORED_IDENTITY_PATH,
            bot_registry_path=ANCHORED_BOT_REGISTRY_PATH,
            env_deployment_role_override=os.environ.get("BELLWETHER_DEPLOYMENT_ROLE"),
            env_bot_registry_override=reg_attempts[0] if reg_attempts else None,
            env_bot_registry_overrides=reg_attempts,
            env_identity_path_override=env_ident_attempt,
        )
        s.validate()
        return s
