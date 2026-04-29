import React, { useState, useEffect, useRef, useMemo } from 'react';
import { Phone, AlertTriangle, Activity, Filter, Search, X, ChevronRight } from 'lucide-react';

/**
 * VoIP Monitor - Frontend tipo sngrep
 *
 * Vistas:
 *  1. Lista de llamadas en vivo (como sngrep pantalla principal)
 *  2. Ladder diagram del flujo SIP (tecla Enter en sngrep)
 *  3. Métricas RTP por llamada (jitter/MOS/loss en tiempo real)
 *  4. Dashboard de alertas
 *  5. Buscador con filtros estilo Wireshark
 */

const API_BASE = import.meta.env.VITE_API_BASE || 'http://localhost:8000';
const WS_URL = import.meta.env.VITE_WS_URL || 'ws://localhost:8000/ws/live';

// ============================================================
// HOOKS
// ============================================================

function useWebSocket(url, onMessage) {
  const wsRef = useRef(null);
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    let reconnectTimer;
    function connect() {
      const ws = new WebSocket(url);
      wsRef.current = ws;
      ws.onopen = () => setConnected(true);
      ws.onclose = () => {
        setConnected(false);
        reconnectTimer = setTimeout(connect, 3000);
      };
      ws.onmessage = (e) => {
        try { onMessage(JSON.parse(e.data)); } catch {}
      };
    }
    connect();
    return () => { clearTimeout(reconnectTimer); wsRef.current?.close(); };
  }, [url]);

  return { connected, send: (m) => wsRef.current?.send(JSON.stringify(m)) };
}

// ============================================================
// UTILITIES
// ============================================================

const mosColor = (mos) => {
  if (!mos) return 'text-slate-400';
  if (mos >= 4.0) return 'text-green-400';
  if (mos >= 3.5) return 'text-yellow-400';
  if (mos >= 2.5) return 'text-orange-400';
  return 'text-red-400';
};

const stateColor = (state) => {
  const map = {
    trying: 'bg-blue-500/20 text-blue-300 border-blue-500/30',
    ringing: 'bg-yellow-500/20 text-yellow-300 border-yellow-500/30',
    established: 'bg-green-500/20 text-green-300 border-green-500/30',
    terminated: 'bg-slate-500/20 text-slate-300 border-slate-500/30',
    cancelled: 'bg-orange-500/20 text-orange-300 border-orange-500/30',
  };
  for (const key in map) if (state?.includes(key)) return map[key];
  if (state?.startsWith('failed_')) return 'bg-red-500/20 text-red-300 border-red-500/30';
  return 'bg-slate-600/20 text-slate-300';
};

const fmtTime = (ts) => new Date(ts * 1000).toLocaleTimeString('es', { hour12: false });
const fmtDuration = (s) => {
  if (!s) return '-';
  const m = Math.floor(s / 60);
  const sec = Math.floor(s % 60);
  return `${m}:${String(sec).padStart(2, '0')}`;
};

// ============================================================
// LADDER DIAGRAM (flujo SIP estilo sngrep)
// ============================================================

function LadderDiagram({ messages }) {
  if (!messages?.length) return <div className="text-slate-400 p-4">Sin mensajes SIP</div>;

  // Identificar participantes únicos (IP:puerto)
  const participants = useMemo(() => {
    const set = new Set();
    messages.forEach(m => { set.add(m.src); set.add(m.dst); });
    return Array.from(set);
  }, [messages]);

  const colWidth = 200;
  const rowHeight = 44;
  const headerHeight = 60;
  const width = Math.max(600, participants.length * colWidth + 40);
  const height = messages.length * rowHeight + headerHeight + 40;

  const posOf = (ep) => {
    const idx = participants.indexOf(ep);
    return 20 + idx * colWidth + colWidth / 2;
  };

  return (
    <div className="bg-slate-900 rounded-lg p-4 overflow-auto">
      <svg width={width} height={height} className="font-mono">
        {/* Encabezados con IPs */}
        {participants.map((p, i) => (
          <g key={p}>
            <rect x={20 + i * colWidth + 10} y={10} width={colWidth - 20}
                  height={40} rx={6} fill="#1e293b" stroke="#334155"/>
            <text x={20 + i * colWidth + colWidth / 2} y={35}
                  textAnchor="middle" fill="#cbd5e1" fontSize="12">{p}</text>
            {/* Línea vertical */}
            <line x1={posOf(p)} y1={headerHeight} x2={posOf(p)} y2={height - 20}
                  stroke="#334155" strokeDasharray="4 4"/>
          </g>
        ))}

        {/* Mensajes */}
        {messages.map((m, i) => {
          const y = headerHeight + i * rowHeight + 20;
          const x1 = posOf(m.src);
          const x2 = posOf(m.dst);
          const isResponse = m.direction === 'response';
          const color = isResponse
            ? (m.method_or_status?.startsWith('2') ? '#4ade80'
               : m.method_or_status?.startsWith('4') || m.method_or_status?.startsWith('5') ? '#f87171'
               : '#fbbf24')
            : '#60a5fa';

          return (
            <g key={i}>
              <text x={15} y={y - 4} fill="#64748b" fontSize="10"
                    textAnchor="end">{fmtTime(m.timestamp)}</text>
              <line x1={x1} y1={y} x2={x2} y2={y} stroke={color} strokeWidth="2"
                    markerEnd="url(#arrow)"/>
              <text x={(x1 + x2) / 2} y={y - 6} textAnchor="middle"
                    fill={color} fontSize="12" fontWeight="600">
                {m.method_or_status}
              </text>
            </g>
          );
        })}

        <defs>
          <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5"
                  markerWidth="6" markerHeight="6" orient="auto">
            <path d="M 0 0 L 10 5 L 0 10 z" fill="#cbd5e1"/>
          </marker>
        </defs>
      </svg>
    </div>
  );
}

// ============================================================
// RTP STATS PANEL
// ============================================================

function RTPStats({ streams }) {
  if (!streams?.length) {
    return (
      <div className="bg-slate-800/50 rounded-lg p-4 text-slate-400 text-sm">
        Sin streams RTP detectados para esta llamada
      </div>
    );
  }

  return (
    <div className="space-y-2">
      {streams.map((s, i) => (
        <div key={i} className="bg-slate-800/50 rounded-lg p-3 border border-slate-700">
          <div className="flex justify-between items-center mb-2">
            <span className="text-xs text-slate-400 font-mono">SSRC {s.ssrc}</span>
            <span className={`text-lg font-bold ${mosColor(s.mos)}`}>MOS {s.mos}</span>
          </div>
          <div className="text-xs text-slate-300 mb-2 font-mono">
            {s.src} → {s.dst} · PT={s.payload_type}
          </div>
          <div className="grid grid-cols-4 gap-2 text-xs">
            <Metric label="Jitter" value={`${s.jitter_ms}ms`}
                    alert={s.jitter_ms > 50} warn={s.jitter_ms > 20}/>
            <Metric label="Loss" value={`${s.loss_pct}%`}
                    alert={s.loss_pct > 3} warn={s.loss_pct > 1}/>
            <Metric label="Paquetes" value={s.packets}/>
            <Metric label="Duración" value={`${s.duration_s}s`}/>
          </div>
        </div>
      ))}
    </div>
  );
}

function Metric({ label, value, alert, warn }) {
  const cls = alert ? 'text-red-400' : warn ? 'text-yellow-400' : 'text-slate-200';
  return (
    <div>
      <div className="text-slate-500 uppercase tracking-wider text-[10px]">{label}</div>
      <div className={`font-mono ${cls}`}>{value}</div>
    </div>
  );
}

// ============================================================
// ALERTS PANEL
// ============================================================

function AlertsPanel({ alerts }) {
  if (!alerts?.length) return null;
  return (
    <div className="space-y-1">
      {alerts.map((a, i) => (
        <div key={i} className={`flex items-start gap-2 p-2 rounded text-xs
          ${a.severity === 'critical' ? 'bg-red-900/30 border border-red-700/50 text-red-200'
                                       : 'bg-yellow-900/30 border border-yellow-700/50 text-yellow-200'}`}>
          <AlertTriangle size={14} className="shrink-0 mt-0.5"/>
          <div>
            <div className="font-semibold">{a.message}</div>
            {a.metric && <div className="text-slate-400">
              {a.metric}: {a.value} (umbral {a.threshold})
            </div>}
          </div>
        </div>
      ))}
    </div>
  );
}

// ============================================================
// CALL DETAIL MODAL
// ============================================================

function CallDetail({ callId, onClose }) {
  const [data, setData] = useState(null);

  useEffect(() => {
    if (!callId) return;
    fetch(`${API_BASE}/api/calls/${encodeURIComponent(callId)}`)
      .then(r => r.json()).then(setData).catch(() => setData({ error: true }));
  }, [callId]);

  if (!callId) return null;

  return (
    <div className="fixed inset-0 bg-black/70 backdrop-blur-sm z-50 flex items-center justify-center p-4">
      <div className="bg-slate-900 rounded-xl border border-slate-700 max-w-6xl w-full max-h-[90vh] overflow-hidden flex flex-col">
        <div className="flex items-center justify-between p-4 border-b border-slate-700">
          <div>
            <h2 className="text-lg font-semibold text-white">Detalle de llamada</h2>
            <p className="text-xs text-slate-400 font-mono">{callId}</p>
          </div>
          <button onClick={onClose} className="text-slate-400 hover:text-white">
            <X size={20}/>
          </button>
        </div>
        <div className="overflow-auto p-4 flex-1">
          {!data && <div className="text-slate-400">Cargando...</div>}
          {data?.error && <div className="text-red-400">Llamada no encontrada</div>}
          {data && !data.error && (
            <div className="space-y-4">
              <div className="grid grid-cols-3 gap-3 text-sm">
                <InfoBox label="From" value={data.from}/>
                <InfoBox label="To" value={data.to}/>
                <InfoBox label="Estado" value={<span className={`px-2 py-0.5 rounded border text-xs ${stateColor(data.state)}`}>{data.state}</span>}/>
              </div>
              {data.alerts?.length > 0 && (
                <div>
                  <h3 className="text-sm font-semibold text-white mb-2">Alertas</h3>
                  <AlertsPanel alerts={data.alerts}/>
                </div>
              )}
              <div>
                <h3 className="text-sm font-semibold text-white mb-2">Flujo SIP</h3>
                <LadderDiagram messages={data.messages}/>
              </div>
              <div>
                <h3 className="text-sm font-semibold text-white mb-2">Streams RTP</h3>
                <RTPStats streams={data.rtp_streams}/>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

function InfoBox({ label, value }) {
  return (
    <div className="bg-slate-800/50 rounded-lg p-2 border border-slate-700">
      <div className="text-[10px] uppercase tracking-wider text-slate-500">{label}</div>
      <div className="text-sm text-slate-200 truncate font-mono">{value || '-'}</div>
    </div>
  );
}

// ============================================================
// MAIN APP
// ============================================================

export default function App() {
  const [calls, setCalls] = useState([]);
  const [alerts, setAlerts] = useState([]);
  const [selectedCall, setSelectedCall] = useState(null);
  const [filter, setFilter] = useState('');
  const [stats, setStats] = useState(null);

  // Cargar llamadas en vivo cada 3s
  useEffect(() => {
    const fetchCalls = () => {
      fetch(`${API_BASE}/api/calls/live`).then(r => r.json()).then(setCalls).catch(() => {});
      fetch(`${API_BASE}/api/stats/summary?minutes=15`).then(r => r.json()).then(setStats).catch(() => {});
    };
    fetchCalls();
    const t = setInterval(fetchCalls, 3000);
    return () => clearInterval(t);
  }, []);

  // WebSocket para eventos en vivo
  const { connected } = useWebSocket(WS_URL, (msg) => {
    if (msg.type === 'alert') {
      setAlerts(prev => [{ ...msg.alert, call_id: msg.call_id, ts: Date.now() }, ...prev].slice(0, 50));
    }
  });

  const filtered = calls.filter(c => {
    if (!filter) return true;
    const f = filter.toLowerCase();
    return c.from?.toLowerCase().includes(f) ||
           c.to?.toLowerCase().includes(f) ||
           c.call_id?.toLowerCase().includes(f);
  });

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      {/* Header */}
      <header className="bg-slate-900 border-b border-slate-800 px-6 py-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-3">
            <Phone className="text-blue-400" size={22}/>
            <h1 className="text-lg font-semibold">VoIP Monitor</h1>
            <span className={`text-xs px-2 py-0.5 rounded-full ${connected ? 'bg-green-500/20 text-green-400' : 'bg-red-500/20 text-red-400'}`}>
              {connected ? '● live' : '○ offline'}
            </span>
          </div>
          <div className="flex gap-4 text-sm">
            {stats?.rtp && (
              <>
                <Stat label="MOS prom" value={stats.rtp.avg_mos?.toFixed(2) || '-'}
                      color={mosColor(stats.rtp.avg_mos)}/>
                <Stat label="Jitter prom" value={`${stats.rtp.avg_jitter?.toFixed(1) || 0}ms`}/>
                <Stat label="Loss prom" value={`${stats.rtp.avg_loss?.toFixed(1) || 0}%`}/>
                <Stat label="Streams" value={stats.rtp.streams || 0}/>
              </>
            )}
          </div>
        </div>
      </header>

      <div className="flex">
        {/* Sidebar con alertas */}
        <aside className="w-80 border-r border-slate-800 bg-slate-900/50 p-4 h-[calc(100vh-57px)] overflow-auto">
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-400 mb-3 flex items-center gap-2">
            <AlertTriangle size={14}/> Alertas recientes
          </h2>
          {alerts.length === 0
            ? <div className="text-sm text-slate-500 italic">Sin alertas</div>
            : <div className="space-y-2">
                {alerts.map((a, i) => (
                  <button key={i} onClick={() => setSelectedCall(a.call_id)}
                          className={`w-full text-left p-2 rounded border text-xs transition
                            ${a.severity === 'critical'
                              ? 'bg-red-900/20 border-red-700/40 hover:bg-red-900/30'
                              : 'bg-yellow-900/20 border-yellow-700/40 hover:bg-yellow-900/30'}`}>
                    <div className="font-semibold">{a.message}</div>
                    <div className="text-slate-400 mt-0.5 font-mono truncate">{a.call_id}</div>
                  </button>
                ))}
              </div>
          }
        </aside>

        {/* Lista de llamadas */}
        <main className="flex-1 p-4 overflow-auto h-[calc(100vh-57px)]">
          <div className="flex items-center gap-3 mb-4">
            <div className="relative flex-1 max-w-md">
              <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-500"/>
              <input
                type="text" value={filter} onChange={e => setFilter(e.target.value)}
                placeholder="Filtrar por from / to / call-id..."
                className="w-full pl-9 pr-3 py-2 bg-slate-900 border border-slate-700 rounded-lg text-sm focus:outline-none focus:border-blue-500"
              />
            </div>
            <span className="text-sm text-slate-400">
              {filtered.length} llamada{filtered.length !== 1 ? 's' : ''} activa{filtered.length !== 1 ? 's' : ''}
            </span>
          </div>

          <div className="bg-slate-900 rounded-lg border border-slate-800 overflow-hidden">
            <table className="w-full text-sm">
              <thead className="bg-slate-800/50 text-xs uppercase tracking-wider text-slate-400">
                <tr>
                  <th className="text-left p-3">Estado</th>
                  <th className="text-left p-3">From</th>
                  <th className="text-left p-3">To</th>
                  <th className="text-left p-3">Duración</th>
                  <th className="text-left p-3">MOS</th>
                  <th className="text-left p-3">Streams</th>
                  <th className="text-left p-3">Alertas</th>
                  <th className="text-right p-3"></th>
                </tr>
              </thead>
              <tbody>
                {filtered.length === 0 && (
                  <tr><td colSpan={8} className="p-8 text-center text-slate-500">
                    No hay llamadas activas
                  </td></tr>
                )}
                {filtered.map(c => {
                  const bestMos = c.rtp_streams?.length
                    ? Math.min(...c.rtp_streams.map(s => s.mos || 5)) : null;
                  return (
                    <tr key={c.call_id} onClick={() => setSelectedCall(c.call_id)}
                        className="border-t border-slate-800 hover:bg-slate-800/50 cursor-pointer transition">
                      <td className="p-3">
                        <span className={`px-2 py-0.5 rounded border text-xs ${stateColor(c.state)}`}>
                          {c.state}
                        </span>
                      </td>
                      <td className="p-3 font-mono text-xs truncate max-w-[200px]">{c.from}</td>
                      <td className="p-3 font-mono text-xs truncate max-w-[200px]">{c.to}</td>
                      <td className="p-3 font-mono">{fmtDuration(c.duration)}</td>
                      <td className={`p-3 font-mono font-semibold ${mosColor(bestMos)}`}>
                        {bestMos?.toFixed(2) || '-'}
                      </td>
                      <td className="p-3">{c.rtp_streams?.length || 0}</td>
                      <td className="p-3">
                        {c.alerts_count > 0
                          ? <span className="px-2 py-0.5 rounded bg-red-500/20 text-red-300 text-xs">{c.alerts_count}</span>
                          : <span className="text-slate-600">-</span>}
                      </td>
                      <td className="p-3 text-right">
                        <ChevronRight size={16} className="text-slate-500 inline"/>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {/* Resumen hangups */}
          {stats?.hangups_by_category?.length > 0 && (
            <div className="mt-4 bg-slate-900 rounded-lg border border-slate-800 p-4">
              <h3 className="text-sm font-semibold text-slate-300 mb-3">Cuelgues por categoría (últimos 15 min)</h3>
              <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
                {stats.hangups_by_category.map(h => (
                  <div key={h.category} className="bg-slate-800/50 rounded px-3 py-2">
                    <div className="text-xs text-slate-400 capitalize">{h.category?.replace('_', ' ')}</div>
                    <div className="text-lg font-semibold text-slate-200">{h.n}</div>
                  </div>
                ))}
              </div>
            </div>
          )}
        </main>
      </div>

      <CallDetail callId={selectedCall} onClose={() => setSelectedCall(null)}/>
    </div>
  );
}

function Stat({ label, value, color = 'text-slate-200' }) {
  return (
    <div className="text-right">
      <div className="text-[10px] uppercase tracking-wider text-slate-500">{label}</div>
      <div className={`font-mono font-semibold ${color}`}>{value}</div>
    </div>
  );
}
