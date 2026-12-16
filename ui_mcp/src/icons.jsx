import {
  Activity,
  AlertTriangle,
  Bell,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Cpu,
  Download,
  ExternalLink,
  FileCode2,
  FolderGit2,
  Gauge,
  Layers,
  Network,
  Pencil,
  Play,
  Power,
  RefreshCw,
  RotateCcw,
  Send,
  Shield,
  ShieldAlert,
  ShieldCheck,
  Sliders,
  Sparkles,
  Tag,
  Terminal,
  Trash2,
  Volume2,
  VolumeX,
  Wifi,
  X,
  Zap,
} from "lucide";

export const ICONS = {
  Activity,
  AlertTriangle,
  Bell,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Cpu,
  Download,
  ExternalLink,
  FileCode2,
  FolderGit2,
  Gauge,
  Layers,
  Network,
  Pencil,
  Play,
  Power,
  RefreshCw,
  RotateCcw,
  Send,
  Shield,
  ShieldAlert,
  ShieldCheck,
  Sliders,
  Sparkles,
  Tag,
  Terminal,
  Trash2,
  Volume2,
  VolumeX,
  Wifi,
  X,
  Zap,
};

export function Icon({ name, size = 15, strokeWidth = 1.85, className = "" }) {
  const nodes = ICONS[name];
  if (!nodes) return null;
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={`ks-icon ${className}`}
      aria-hidden="true"
    >
      {nodes.map(([tag, attrs], idx) => {
        const Tag = tag;
        return <Tag key={idx} {...attrs} />;
      })}
    </svg>
  );
}

export function BrandLogo({ size = 20 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 28 28" fill="none" aria-hidden="true" className="ks-brand-svg">
      <defs>
        <linearGradient id="ksGrad" x1="3" y1="2" x2="25" y2="26" gradientUnits="userSpaceOnUse">
          <stop offset="0%" stopColor="#38bdf8" />
          <stop offset="100%" stopColor="#22c55e" />
        </linearGradient>
      </defs>
      <path
        d="M14 2.5L23.5 6.3V13.4C23.5 19.2 19.4 23.8 14 25.5C8.6 23.8 4.5 19.2 4.5 13.4V6.3L14 2.5Z"
        fill="url(#ksGrad)"
        fillOpacity="0.16"
        stroke="url(#ksGrad)"
        strokeWidth="2"
        strokeLinejoin="round"
      />
      <path
        d="M15.2 8.2L10.3 14.4H14.1L12.8 19.8L17.7 13.6H13.9L15.2 8.2Z"
        fill="url(#ksGrad)"
      />
    </svg>
  );
}
