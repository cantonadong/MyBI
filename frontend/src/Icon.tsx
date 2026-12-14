import {
  AppWindow, ChartNoAxesGantt, BetweenHorizontalEnd,ChartArea, ChartBellCurve, ChartCandlestick, ChartColumn, ChartColumnBig,
  ChartColumnDecreasing, ChartLine, ChartNoAxesCombined, ChartPie, ChartRadar, ChartScatter, Check, ChevronLeft, ChevronRight, CircleCheck, CircleDashed, CircleX,
  Clock, Columns2PlusLeft, Copy, Database, Disc3, Download, EllipsisVertical, Eye, EyeOff, FileChartColumn, FileCode, FilePlus, Folder, Funnel, Gauge, Grid3x3, Hash,
  CirclePause, Image, LayoutDashboard, Link, ListOrdered, LoaderCircle, LockKeyhole,
  Map, Network, Pencil, Play, Plus, Redo2, Rows2PlusBottom, Rows2PlusTop, Rows3, Settings, Share2, Square, Table, Trash, Type, Undo2, Upload, User, Users, Waypoints, X,
  Archive, BadgeCheck, Calculator, FlaskConical, History, Lightbulb, Scale, Search, ShieldAlert, ShieldCheck,
  Cable, CircleUser, FileOutput, Globe, IdCard, Languages, LayoutTemplate, LibraryBig, Monitor, Palette, Percent, Plug, Save, Split,
  type LucideIcon,
} from 'lucide-react';

// Every interface icon comes from Lucide (https://github.com/lucide-icons/lucide); pick new ones there and map a name here.
const icons: Record<string, LucideIcon> = {
  add: Plus, remove: X, close: X, image: Image, grip: EllipsisVertical, copy: Copy, check: Check, 'chevron-right': ChevronRight, 'chevron-left': ChevronLeft,
  publish: Upload, unpublish: EyeOff, view: Eye, edit: Pencil, delete: Trash, upload: Upload, download: Download, share: Share2, link: Link,
  datasets: Database, report: FileChartColumn, schedule: Clock, run: Play, stop: Square, portal: AppWindow, folder: Folder, new: FilePlus, settings: Settings,
  sql: FileCode, user: User, roles: Users, permissions: LockKeyhole, undo: Undo2, redo: Redo2, title: Type,
  // Experiments (实验): module, discovery search, health ok / alert, decision, sample size, metric certify / deprecate.
  experiment: FlaskConical, forest: ChartNoAxesGantt, search: Search, 'health-ok': ShieldCheck, 'health-alert': ShieldAlert, decision: Scale, calculator: Calculator, certify: BadgeCheck, archive: Archive, history: History, insight: Lightbulb,
  // Navigation sub-menu items (MyLab, users and permissions, settings sections).
  templates: LayoutTemplate, 'metric-library': LibraryBig, 'data-source': Plug, allocation: Split, role: IdCard,
  profile: CircleUser, 'public-access': Globe, connections: Cable, palette: Palette, formats: Percent, display: Monitor, save: Save, language: Languages, export: FileOutput,
  // Flow (定时任务) node actions: add an upstream (left) column task, add a sibling, link upstream (many into one) / downstream (one into many), run order.
  'add-upstream': Columns2PlusLeft, 'add-sibling': BetweenHorizontalEnd, 'link-upstream': Rows2PlusTop, 'link-downstream': Rows2PlusBottom, parallel: Rows3, serial: ListOrdered,
  // Run status (RunStatus): running, waiting, failed, succeeded, never run.
  'status-running': LoaderCircle, 'status-waiting': CirclePause, 'status-failed': CircleX, 'status-success': CircleCheck, 'status-idle': CircleDashed,
  // Chart types
  kpi: Hash, table: Table, bar: ChartColumn, line: ChartLine, area: ChartArea, mixed: ChartNoAxesCombined, candlestick: ChartCandlestick, pie: ChartPie,
  scatter: ChartScatter, radar: ChartRadar, funnel: Funnel, gauge: Gauge, waterfall: ChartColumnDecreasing, heatmap: Grid3x3, histogram: ChartColumnBig,
  boxplot: ChartBellCurve, tree: Network, treemap: LayoutDashboard, sunburst: Disc3, sankey: Waypoints, map: Map,
};

export function Icon({ name, size = 22 }: { name: string; size?: number }) {
  if (name === 'comment') return <span className="comment-icon" aria-hidden="true" />;
  const Glyph = icons[name];
  return Glyph ? <Glyph size={size} strokeWidth={1.7} aria-hidden="true" /> : null;
}
