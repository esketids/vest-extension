"""EVM wallet signer and EIP-1193/EIP-6963 browser provider bridge for headless login.

The private key stays strictly in Python; only the public address and signed
responses cross into the browser context via Playwright's expose_function.
"""

import json
from typing import Any

from eth_account import Account
from eth_account.messages import encode_defunct, encode_typed_data


def _normalize_sig_hex(signed: Any) -> str:
    sig_hex = signed.signature.hex()
    return sig_hex if sig_hex.startswith("0x") else f"0x{sig_hex}"


class WalletSigner:
    """Signs Ethereum personal messages, EIP-712 typed data, and raw transactions."""

    def __init__(
        self,
        private_key: str,
        address: str | None = None,
        chain_id: str = "0xa4b1",
    ) -> None:
        key = private_key.strip()
        if not key:
            raise ValueError("VEST_WALLET_PRIVATE_KEY is empty.")
        self._account = Account.from_key(key)
        if address and address.strip() and self._account.address.lower() != address.strip().lower():
            raise ValueError(
                f"VEST_WALLET_ADDRESS ({address.strip()}) does not match key address ({self._account.address})."
            )
        self.address: str = self._account.address
        self.chain_id: str = chain_id if str(chain_id).startswith("0x") else hex(int(chain_id))
        self.signatures_signed: list[dict[str, Any]] = []

    def sign_personal(self, message: str) -> str:
        msg = str(message)
        if msg.startswith("0x") and len(msg) > 2:
            try:
                bytes.fromhex(msg[2:])
                signable = encode_defunct(hexstr=msg)
            except ValueError:
                signable = encode_defunct(text=msg)
        else:
            signable = encode_defunct(text=msg)
        sig = _normalize_sig_hex(self._account.sign_message(signable))
        self.signatures_signed.append({"method": "personal_sign", "length": len(msg)})
        return sig

    def sign_typed_data(self, typed_data: str | dict[str, Any]) -> str:
        payload = json.loads(typed_data) if isinstance(typed_data, str) else typed_data
        signable = encode_typed_data(full_message=payload)
        sig = _normalize_sig_hex(self._account.sign_message(signable))
        self.signatures_signed.append(
            {"method": "eth_signTypedData_v4", "primaryType": payload.get("primaryType")}
        )
        return sig

    def sign_transaction(self, tx: dict[str, Any]) -> str:
        signed = self._account.sign_transaction(tx)
        raw_hex = signed.raw_transaction.hex()
        self.signatures_signed.append({"method": "eth_signTransaction", "to": tx.get("to")})
        return raw_hex if raw_hex.startswith("0x") else f"0x{raw_hex}"

    def _pick_msg_param(self, params: list[Any], addr_first: bool = False) -> str:
        if not params:
            raise ValueError("Missing signing params.")
        if len(params) == 1:
            return str(params[0])
        p0, p1 = str(params[0]), str(params[1])
        if addr_first:
            return p1 if p0.lower() == self.address.lower() else p0
        return p1 if p0.lower() == self.address.lower() else p0

    def handle_rpc(self, method: str, params: list[Any] | None = None) -> Any:
        args = params or []
        if method in ("eth_requestAccounts", "eth_accounts"):
            return [self.address]
        if method == "eth_chainId":
            return self.chain_id
        if method == "net_version":
            return str(int(self.chain_id, 16))
        if method == "wallet_switchEthereumChain":
            if args and isinstance(args[0], dict) and args[0].get("chainId"):
                cid = str(args[0]["chainId"])
                self.chain_id = cid if cid.startswith("0x") else hex(int(cid))
            return None
        if method == "wallet_addEthereumChain":
            if args and isinstance(args[0], dict) and args[0].get("chainId"):
                cid = str(args[0]["chainId"])
                self.chain_id = cid if cid.startswith("0x") else hex(int(cid))
            return None
        if method in ("wallet_requestPermissions", "wallet_getPermissions"):
            return [{"parentCapability": "eth_accounts"}]
        if method == "personal_sign":
            return self.sign_personal(self._pick_msg_param(args, addr_first=False))
        if method == "eth_sign":
            return self.sign_personal(self._pick_msg_param(args, addr_first=True))
        if method in ("eth_signTypedData_v4", "eth_signTypedData"):
            data = args[1] if len(args) > 1 else args[0]
            return self.sign_typed_data(data)
        if method == "eth_signTransaction":
            if not args or not isinstance(args[0], dict):
                raise ValueError("eth_signTransaction requires a transaction object.")
            return self.sign_transaction(args[0])
        raise ValueError(f"Unsupported EIP-1193 wallet RPC method: {method}")


_EIP1193_INIT_JS = """
({ address, chainId }) => {
  if (window.__vestHeadlessWalletInstalled) return;
  window.__vestHeadlessWalletInstalled = true;

  const listeners = new Map();
  const emit = (event, payload) => {
    const set = listeners.get(event);
    if (!set) return;
    for (const fn of set) {
      try { fn(payload); } catch (_err) {}
    }
  };

  const provider = {
    isMetaMask: true,
    isVestHeadlessWallet: true,
    selectedAddress: address,
    chainId,
    networkVersion: String(parseInt(chainId, 16)),
    isConnected: () => true,
    on: (event, fn) => {
      if (!listeners.has(event)) listeners.set(event, new Set());
      listeners.get(event).add(fn);
      return provider;
    },
    removeListener: (event, fn) => {
      listeners.get(event)?.delete(fn);
      return provider;
    },
    request: async ({ method, params }) => {
      const res = await window.__vestHeadlessWalletRpc({ method, params: params || [] });
      if (res && res.error) {
        const err = new Error(res.error);
        err.code = 4001;
        throw err;
      }
      if (method === "eth_requestAccounts") {
        provider.selectedAddress = address;
        emit("accountsChanged", [address]);
      } else if (method === "wallet_switchEthereumChain" && params?.[0]?.chainId) {
        provider.chainId = params[0].chainId;
        provider.networkVersion = String(parseInt(provider.chainId, 16));
        emit("chainChanged", provider.chainId);
      }
      return res.result;
    },
    enable: () => provider.request({ method: "eth_requestAccounts" }),
  };

  window.ethereum = provider;

  const info = {
    uuid: "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
    name: "Vest Headless Wallet",
    icon: "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'/>",
    rdns: "com.vest.headless",
  };
  const announce = () => {
    window.dispatchEvent(
      new CustomEvent("eip6963:announceProvider", { detail: Object.freeze({ info, provider }) })
    );
  };
  window.addEventListener("eip6963:requestProvider", announce);
  announce();
}
"""


async def attach_wallet_provider(context: Any, signer: WalletSigner) -> None:
    """Expose Python signing RPC to a Playwright BrowserContext and inject EIP-1193/EIP-6963."""
    async def rpc_bridge(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            result = signer.handle_rpc(str(payload.get("method", "")), payload.get("params"))
            return {"result": result}
        except Exception as exc:
            return {"error": str(exc)}

    await context.expose_function("__vestHeadlessWalletRpc", rpc_bridge)
    await context.add_init_script(
        f"({_EIP1193_INIT_JS})({json.dumps({'address': signer.address, 'chainId': signer.chain_id})});"
    )
