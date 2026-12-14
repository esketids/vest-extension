"""Configuration for the standalone headless Vest Markets runner."""

from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import sys

DEFAULT_BASE_URL = "https://next.vestmarkets.com"
DEFAULT_SYMBOLS = ["BTC-PERP", "NVDA-USD-PERP"]
DEFAULT_AUTHORIZED_ACCOUNT_ID = "00000000-0000-0000-0000-000000000000"
DEFAULT_AUTHORIZED_ACCOUNT_NAME = "YOUR_ACCOUNT_NAME"
DEFAULT_MAX_ORDER_NOTIONAL_USD = 250.0
DEFAULT_CHAIN_ID = "0xa4b1"
LINUX_CHROMIUM_BINARIES = ("chromium", "chromium-browser", "google-chrome-stable", "google-chrome")


def normalize_symbol(symbol: str) -> str:
    """Normalize a Vest market symbol by trimming whitespace and uppercasing."""
    return symbol.strip().upper()


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def load_dotenv_if_present(env_path: Path | None = None) -> None:
    """Load simple KEY=VALUE lines from .env without overriding already-set env vars."""
    path = env_path or (Path(__file__).resolve().parent / ".env")
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def detect_system_chromium(platform: str | None = None) -> str | None:
    """Return a system Chromium binary path on Linux (e.g. CachyOS/Arch), or None elsewhere."""
    plat = (platform or sys.platform).lower()
    if not plat.startswith("linux"):
        return None
    for binary in LINUX_CHROMIUM_BINARIES:
        found = shutil.which(binary)
        if found:
            return found
    return None


@dataclass
class HeadlessConfig:
    """Runtime settings for the headless Playwright Vest session and MCP server."""

    base_url: str = DEFAULT_BASE_URL
    profile_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent / "profile")
    symbols: list[str] = field(default_factory=lambda: list(DEFAULT_SYMBOLS))
    headless: bool = True
    chromium_executable: str | None = None
    use_system_chromium: bool = True
    no_sandbox: bool = False
    extra_args: list[str] = field(default_factory=list)
    wallet_address: str | None = None
    wallet_private_key: str | None = None
    chain_id: str = DEFAULT_CHAIN_ID
    authorized_account_id: str = DEFAULT_AUTHORIZED_ACCOUNT_ID
    authorized_account_name: str = DEFAULT_AUTHORIZED_ACCOUNT_NAME
    max_order_notional_usd: float = DEFAULT_MAX_ORDER_NOTIONAL_USD

    def resolve_chromium_executable(self, platform: str | None = None) -> str | None:
        """Pick an explicit executable path, else system Chromium on Linux if enabled."""
        if self.chromium_executable:
            return self.chromium_executable
        plat = (platform or sys.platform).lower()
        if self.use_system_chromium and plat.startswith("linux"):
            return detect_system_chromium(plat)
        return None

    def has_wallet_credentials(self) -> bool:
        return bool(self.wallet_private_key and self.wallet_private_key.strip())

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> "HeadlessConfig":
        load_dotenv_if_present(env_path)
        raw_symbols = os.environ.get("VEST_SYMBOLS", "")
        symbols = (
            [normalize_symbol(s) for s in raw_symbols.split(",") if s.strip()]
            if raw_symbols.strip()
            else list(DEFAULT_SYMBOLS)
        )
        raw_profile = os.environ.get("VEST_HEADLESS_PROFILE_DIR", "").strip()
        profile_dir = (
            Path(raw_profile).expanduser().resolve()
            if raw_profile
            else Path(__file__).resolve().parent / "profile"
        )
        raw_exe = os.environ.get("VEST_CHROMIUM_EXECUTABLE", "").strip()
        raw_extra = os.environ.get("VEST_CHROMIUM_ARGS", "")
        extra_args = [a.strip() for a in raw_extra.split(",") if a.strip()]
        raw_addr = os.environ.get("VEST_WALLET_ADDRESS", "").strip()
        raw_key = os.environ.get("VEST_WALLET_PRIVATE_KEY", "").strip()
        return cls(
            base_url=os.environ.get("VEST_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
            profile_dir=profile_dir,
            symbols=symbols,
            headless=_parse_bool(os.environ.get("VEST_HEADLESS"), True),
            chromium_executable=raw_exe or None,
            use_system_chromium=_parse_bool(os.environ.get("VEST_USE_SYSTEM_CHROMIUM"), True),
            no_sandbox=_parse_bool(os.environ.get("VEST_NO_SANDBOX"), False),
            extra_args=extra_args,
            wallet_address=raw_addr or None,
            wallet_private_key=raw_key or None,
            chain_id=os.environ.get("VEST_CHAIN_ID", DEFAULT_CHAIN_ID).strip() or DEFAULT_CHAIN_ID,
            authorized_account_id=os.environ.get(
                "VEST_AUTHORIZED_ACCOUNT_ID", DEFAULT_AUTHORIZED_ACCOUNT_ID
            ),
            authorized_account_name=os.environ.get(
                "VEST_AUTHORIZED_ACCOUNT_NAME", DEFAULT_AUTHORIZED_ACCOUNT_NAME
            ),
            max_order_notional_usd=float(
                os.environ.get("VEST_MAX_ORDER_USD", str(DEFAULT_MAX_ORDER_NOTIONAL_USD))
            ),
        )
