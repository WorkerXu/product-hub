import {
  AppWindow, BellRing, Bot, Braces, Code2, Crosshair, Database, DatabaseZap,
  FileDown, FileSpreadsheet, FileText, FolderOpen, FormInput, GitBranch, Globe,
  Hand, HardDrive, Keyboard, Layers, ListFilter, Mouse, MousePointerClick, Network, Radar,
  RefreshCw, Regex, ScanLine, ScanText, Send, Shield, ShieldAlert, ShieldCheck, Table2, Tags, Terminal,
  Timer, Waypoints, type LucideIcon,
} from "lucide-react";

const categoryIcons: Record<string, LucideIcon> = {
  context: Globe,
  interact: MousePointerClick,
  wait: Timer,
  extract: Database,
  control: GitBranch,
  data: Braces,
  network: Send,
  ai_doc: Bot,
  storage: HardDrive,
  cloak: ShieldCheck,
};

const nodeIcons: Record<string, LucideIcon> = {
  "flow.start": Waypoints,
  "page.tab_scope": Layers,
  "page.network_tap": Radar,
  "page.emulate": AppWindow,
  "page.storage": Database,
  "interact.form": FormInput,
  "interact.focus": Crosshair,
  "interact.keyboard": Keyboard,
  "interact.pointer": Mouse,
  "wait.assert": ShieldCheck,
  "extract.table": Table2,
  "extract.element_info": ScanLine,
  "control.try_catch": ShieldCheck,
  "control.human_checkpoint": ShieldAlert,
  "data.transform": ListFilter,
  "data.text_parse": Regex,
  "data.batch": Layers,
  "code.script": Code2,
  "output.emit": FileDown,
  "net.http_request": Send,
  "net.proxy": Globe,
  "net.notify": BellRing,
  "io.cache": DatabaseZap,
  "doc.parse": FileText,
  "ai.llm": Bot,
  "doc.ocr": ScanText,
  "product.extract_and_group": Tags,
  "io.file": FolderOpen,
  "io.database": FileSpreadsheet,
  "system.shell": Terminal,
  "cloak.identity_switch": RefreshCw,
  "cloak.fingerprint_probe": ShieldCheck,
  "cloak.profile_scope": Shield,
  "cloak.swarm_pool": Network,
  "cloak.human_action": Hand,
};

export function getNodeIcon(type: string, category?: string) {
  return nodeIcons[type] ?? categoryIcons[category ?? ""] ?? Code2;
}
