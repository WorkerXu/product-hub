import { Globe } from "lucide-react";
import chrome from "./assets/browsers/chrome.png";
import edge from "./assets/browsers/edge.png";
import cloakbrowser from "./assets/browsers/cloakbrowser.png";
import geefoxLogo from "./assets/preboot-logo.png";

const artwork: Record<string, string> = {
  chrome,
  "local-chrome": chrome,
  edge,
  "local-edge": edge,
  cloak: cloakbrowser,
  cloakbrowser,
  geefox: geefoxLogo,
  "extension-bridge": geefoxLogo,
};

export function BrowserLogo({ kind, size = 42 }: { kind: string; size?: number }) {
  const asset = artwork[kind];
  return asset ? <img className="desktop-browser-logo" src={asset} width={size} height={size} alt="" />
    : <Globe size={size} strokeWidth={1.5} aria-hidden="true" />;
}
