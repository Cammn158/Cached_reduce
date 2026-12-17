import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import uPlot from "uplot";
import { fmtClock, fmtSec, fmtTok } from "./api.js";

function readCssVar(name, fallback) {
  try {
    const val = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return val || fallback;
  } catch (_) {
    return fallback;
  }
}

export function StepsBarChart({ steps = [], maxBars = 40 }) {
  const wrapRef = useRef(null);
  const [width, setWidth] = useState(520);
  const [hoverIdx, setHoverIdx] = useState(-1);

  useEffect(() => {
    const el = wrapRef.current;
    if (!el) return;
    const update = () => {
      const w = Math.floor(el.getBoundingClientRect().width);
      if (w > 120) setWidth(w);
    };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const slice = useMemo(() => (Array.isArray(steps) ? steps.slice(-maxBars) : []), [steps, maxBars]);
  const height = width < 420 ? 156 : 192;
  const padL = 40;
  const padR = 10;
  const padT = 14;
  const padB = 26;
  const plotW = Math.max(80, width - padL - padR);
  const plotH = height - padT - padB;

  const maxTot = useMemo(() => {
    let m = 1000;
    for (const s of slice) {
      const tot = (Number(s.cache_read_tokens) || 0) + (Number(s.input_tokens) || 0);
      if (tot > m) m = tot;
    }
    return m;
  }, [slice]);

  if (!slice.length) {
    return (
      <div className="ks-chart-empty" ref={wrapRef}>
        Chưa có bước LLM nào trong phạm vi này.
      </div>
    );
  }

  const slotW = plotW / slice.length;
  const barW = Math.max(4, Math.min(22, slotW * 0.72));
  const minLabelGap = 44;
  const labelEvery = Math.max(1, Math.ceil(minLabelGap / Math.max(slotW, 1)));
  const hovered = hoverIdx >= 0 && hoverIdx < slice.length ? slice[hoverIdx] : null;
  const hoverX = hoverIdx >= 0 ? padL + hoverIdx * slotW + slotW / 2 : 0;
  const flipLeft = hoverX > width * 0.56;

  return (
    <div className="ks-chart-wrap" ref={wrapRef} onMouseLeave={() => setHoverIdx(-1)}>
      <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} className="ks-steps-svg">
        {[0, 0.5, 1].map((frac) => {
          const y = padT + plotH * (1 - frac);
          return (
            <g key={frac}>
              <line x1={padL} y1={y} x2={width - padR} y2={y} className="ks-grid-line" />
              <text x={padL - 6} y={y + 3} textAnchor="end" className="ks-axis-label">
                {fmtTok(Math.round(maxTot * frac))}
              </text>
            </g>
          );
        })}

        {slice.map((st, idx) => {
          const cache = Number(st.cache_read_tokens) || 0;
          const fresh = Number(st.input_tokens) || 0;
          const cacheH = (cache / maxTot) * plotH;
          const freshH = (fresh / maxTot) * plotH;
          const x = padL + idx * slotW + (slotW - barW) / 2;
          const cacheY = padT + plotH - cacheH;
          const freshY = cacheY - freshH;
          const isHover = idx === hoverIdx;
          const showLabel =
            idx === 0 ||
            (idx % labelEvery === 0 && (slice.length - 1 - idx) >= Math.max(2, Math.floor(labelEvery * 0.6))) ||
            idx === slice.length - 1;

          return (
            <g
              key={`${st.session_id || ""}-${st.step_index}-${idx}`}
              onMouseEnter={() => setHoverIdx(idx)}
              style={{ cursor: "pointer" }}
            >
              <rect
                x={padL + idx * slotW}
                y={padT}
                width={slotW}
                height={plotH}
                fill={isHover ? "var(--ks-hover-tint)" : "transparent"}
              />
              {cacheH > 0 && (
                <rect
                  x={x}
                  y={cacheY}
                  width={barW}
                  height={Math.max(1, cacheH)}
                  rx="2"
                  className="ks-bar-cache"
                />
              )}
              {freshH > 0 && (
                <rect
                  x={x}
                  y={freshY}
                  width={barW}
                  height={Math.max(1.5, freshH)}
                  rx="2"
                  className={st.is_bloat ? "ks-bar-bloat" : "ks-bar-fresh"}
                />
              )}
              {st.is_cache_miss && (
                <circle cx={x + barW / 2} cy={Math.max(padT + 4, freshY - 5)} r="3.2" className="ks-dot-miss" />
              )}
              {showLabel && (
                <text x={x + barW / 2} y={height - 7} textAnchor="middle" className="ks-axis-label">
                  #{st.step_index}
                </text>
              )}
            </g>
          );
        })}
      </svg>

      {hovered && (
        <div
          className={`ks-tooltip ${flipLeft ? "flip-left" : ""}`}
          style={{
            left: flipLeft ? `${Math.max(8, hoverX - 208)}px` : `${Math.min(width - 208, hoverX + 10)}px`,
            top: "8px",
          }}
        >
          <div className="ks-tt-head">
            <span>Bước #{hovered.step_index}</span>
            <span>{fmtClock(hovered.timestamp)}</span>
          </div>
          <div className="ks-tt-row">
            <span>Cache Read</span>
            <strong className="t-green">
              {fmtTok(hovered.cache_read_tokens)} (
              {(Number(hovered.cache_ratio || 0) <= 1 ? Number(hovered.cache_ratio || 0) * 100 : Number(hovered.cache_ratio || 0)).toFixed(0)}%)
            </strong>
          </div>
          <div className="ks-tt-row">
            <span>Fresh Input</span>
            <strong className={hovered.is_bloat ? "t-warn" : "t-cyan"}>{fmtTok(hovered.input_tokens)}</strong>
          </div>
          <div className="ks-tt-row">
            <span>Độ trễ / Model</span>
            <span>{fmtSec(hovered.total_latency_s)} · {(hovered.model || "").split(" ").slice(-2).join(" ")}</span>
          </div>
          {hovered.is_cache_miss && (
            <div className="ks-tt-warn">Rớt Cache: {hovered.miss_reason || "CACHE_MISS"}</div>
          )}
        </div>
      )}
    </div>
  );
}

export function NetLiveUPlot({ history = [] }) {
  const hostRef = useRef(null);
  const plotRef = useRef(null);
  const [width, setWidth] = useState(360);
  const [themeTick, setThemeTick] = useState(0);

  useEffect(() => {
    const bump = () => setThemeTick((v) => v + 1);
    const mo = new MutationObserver(bump);
    mo.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["class", "style", "data-theme"],
    });
    const mq = window.matchMedia?.("(prefers-color-scheme: dark)");
    mq?.addEventListener?.("change", bump);
    return () => {
      mo.disconnect();
      mq?.removeEventListener?.("change", bump);
    };
  }, []);

  useEffect(() => {
    const el = hostRef.current;
    if (!el) return;
    const measure = () => {
      const w = Math.floor(el.getBoundingClientRect().width);
      if (w > 120) setWidth(w);
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const data = useMemo(() => {
    const list = Array.isArray(history) ? history : [];
    const xs = [];
    const outKb = [];
    const inKb = [];
    const rtt = [];
    for (let i = 0; i < list.length; i++) {
      const pt = list[i] || {};
      xs.push(Number(pt.ts) || i);
      outKb.push(Number(pt.out_kbps) || 0);
      inKb.push(Number(pt.in_kbps) || 0);
      rtt.push(Number(pt.rtt_ms) || 0);
    }
    if (xs.length < 2) {
      const now = Math.floor(Date.now() / 1000);
      return [[now - 1, now], [0, 0], [0, 0], [0, 0]];
    }
    return [xs, outKb, inKb, rtt];
  }, [history]);

  useEffect(() => {
    const el = hostRef.current;
    if (!el || width < 140) return;

    const textMuted = readCssVar("--ks-text-muted", "#8b98a9");
    const gridColor = readCssVar("--ks-border-subtle", "rgba(148,163,184,0.16)");
    const cyan = readCssVar("--ks-cyan", "#38bdf8");
    const green = readCssVar("--ks-green", "#22c55e");
    const amber = readCssVar("--ks-warn", "#eab308");

    const opts = {
      width,
      height: width < 420 ? 150 : 175,
      legend: { show: false },
      cursor: { drag: { x: false, y: false } },
      scales: {
        x: { time: false },
        kbps: { auto: true, range: (u, mn, mx) => [0, Math.max(4, mx * 1.15)] },
        rtt: { auto: true, range: (u, mn, mx) => [0, Math.max(20, mx * 1.2)] },
      },
      axes: [
        {
          stroke: textMuted,
          grid: { show: false },
          ticks: { show: false },
          values: (u, vals) => vals.map((v) => fmtClock(v).slice(0, 5)),
          font: "10px ui-monospace, monospace",
        },
        {
          scale: "kbps",
          stroke: textMuted,
          grid: { stroke: gridColor, width: 1 },
          size: 42,
          values: (u, vals) => vals.map((v) => `${Math.round(v)}K`),
          font: "10px ui-monospace, monospace",
        },
        {
          side: 1,
          scale: "rtt",
          stroke: amber,
          grid: { show: false },
          size: 42,
          values: (u, vals) => vals.map((v) => `${Math.round(v)}ms`),
          font: "10px ui-monospace, monospace",
        },
      ],
      series: [
        {},
        { label: "Out KB/s", scale: "kbps", stroke: cyan, width: 1.8 },
        { label: "In KB/s", scale: "kbps", stroke: green, width: 1.8 },
        { label: "RTT ms", scale: "rtt", stroke: amber, width: 1.5, dash: [4, 3] },
      ],
    };

    if (plotRef.current) {
      plotRef.current.destroy();
      plotRef.current = null;
    }
    el.innerHTML = "";
    plotRef.current = new uPlot(opts, data, el);

    return () => {
      if (plotRef.current) {
        plotRef.current.destroy();
        plotRef.current = null;
      }
    };
  }, [width, themeTick]);

  useEffect(() => {
    if (plotRef.current) {
      plotRef.current.setData(data);
    }
  }, [data]);

  return (
    <div className="ks-uplot-shell">
      <div className="ks-uplot-legend">
        <span><i className="dot-cyan" />Out KB/s</span>
        <span><i className="dot-green" />In KB/s</span>
        <span><i className="dot-warn" />RTT ms</span>
      </div>
      <div ref={hostRef} className="ks-uplot-host" />
    </div>
  );
}
