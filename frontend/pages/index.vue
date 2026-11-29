<template>
  <div class="space-y-4">
    <!-- Upstream Update Notification -->
    <div
      v-if="updateInfo?.update_available && !updateDismissed"
      class="rounded-xl border border-amber-300 bg-gradient-to-r from-amber-50 to-orange-50 p-4 shadow-sm"
    >
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div class="flex items-start gap-3">
          <div class="w-9 h-9 rounded-full bg-amber-100 border border-amber-300 text-amber-700 flex items-center justify-center shrink-0 mt-0.5">
            <ArrowUpCircle class="w-5 h-5 text-amber-600 animate-bounce" />
          </div>
          <div>
            <div class="flex items-center gap-2">
              <span class="text-sm font-bold text-amber-950">NexoPanel Update Available</span>
              <span class="px-2 py-0.5 text-[10px] font-bold rounded-full bg-amber-200 text-amber-800 uppercase tracking-wide">
                {{ updateInfo.commits_behind ? `${updateInfo.commits_behind} commits behind` : 'New Version' }}
              </span>
            </div>
            <p class="text-[12px] text-amber-900 mt-1">
              Currently Installed:
              <span class="font-mono font-semibold bg-white/70 px-1.5 py-0.5 rounded border border-amber-200">{{ updateInfo.current_commit_short || 'v' + updateInfo.current_version }}</span>
              <span class="mx-1.5">➔</span>
              Latest Remote Git:
              <span class="font-mono font-semibold bg-emerald-100 text-emerald-800 px-1.5 py-0.5 rounded border border-emerald-300">{{ updateInfo.latest_commit_short || updateInfo.latest_version }}</span>
            </p>
            <p v-if="updateInfo.latest_commit_message" class="text-[11px] text-amber-800 mt-1">
              Latest commit: <span class="font-medium text-slate-900">{{ updateInfo.latest_commit_message }}</span>
            </p>
            <div v-if="updateInfo.recent_commits?.length" class="mt-2.5 space-y-1">
              <p class="text-[10px] font-bold uppercase tracking-wider text-amber-900">Upstream Changes on main:</p>
              <div
                v-for="c in updateInfo.recent_commits.slice(0, 3)"
                :key="c.sha"
                class="flex items-center gap-2 text-[11px] text-slate-800 bg-white/60 p-1.5 rounded border border-amber-200/60"
              >
                <span class="font-mono text-[10px] bg-amber-100 text-amber-800 rounded px-1.5 py-0.5 font-semibold shrink-0">{{ c.short_sha }}</span>
                <span class="truncate font-medium flex-1">{{ c.message }}</span>
              </div>
            </div>
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NuxtLink to="/terminal" class="np-btn-primary inline-flex items-center gap-1.5">
            <Terminal class="w-3.5 h-3.5" />
            <span>Open Terminal</span>
          </NuxtLink>
          <a :href="updateInfo.repo_url" target="_blank" rel="noopener" class="np-btn-secondary">GitHub</a>
          <button @click="loadUpdateStatus(true)" :disabled="checkingUpdate" class="np-btn-secondary">
            {{ checkingUpdate ? 'Checking...' : 'Check Again' }}
          </button>
          <button @click="dismissUpdate" class="np-btn-secondary">Dismiss</button>
        </div>
      </div>
      <div class="mt-3.5 rounded-lg border border-amber-200 bg-white p-3 space-y-1.5">
        <p class="text-[11px] font-semibold text-slate-800">To apply updates in 5 seconds without rebuild downtime:</p>
        <div class="flex items-center gap-2">
          <code class="flex-1 text-[11px] font-mono bg-slate-900 text-emerald-400 p-2 rounded break-all select-all font-semibold">{{ updateInfo.update_command }}</code>
          <button @click="copyUpdateCommand" class="np-btn-secondary shrink-0 text-emerald-700 font-medium">
            {{ copied ? '✓ Copied' : 'Copy' }}
          </button>
        </div>
      </div>
    </div>

    <!-- Persistent Mini Pill if dismissed but update still available -->
    <div
      v-else-if="updateInfo?.update_available && updateDismissed"
      class="flex items-center justify-between p-3 rounded-lg bg-amber-50 border border-amber-300 text-xs text-amber-950 shadow-sm"
    >
      <div class="flex items-center gap-2">
        <span class="w-2.5 h-2.5 rounded-full bg-amber-500 animate-pulse"></span>
        <span class="font-semibold">NexoPanel Update Available:</span>
        <span class="font-mono text-[11px] bg-amber-100 text-amber-800 px-1.5 py-0.5 rounded font-semibold">{{ updateInfo.latest_commit_short }}</span>
        <span v-if="updateInfo.commits_behind" class="text-amber-800 font-medium">({{ updateInfo.commits_behind }} commits behind)</span>
      </div>
      <div class="flex items-center gap-3">
        <button @click="updateDismissed = false" class="text-emerald-700 font-semibold hover:underline">
          View Details & Update
        </button>
        <button @click="loadUpdateStatus(true)" :disabled="checkingUpdate" class="text-slate-500 hover:text-slate-800">
          {{ checkingUpdate ? 'Checking...' : 'Recheck' }}
        </button>
      </div>
    </div>
    <div
      v-else-if="updateInfo?.error && !updateDismissed"
      class="rounded-lg border border-slate-200 bg-white px-3 py-2 text-[11px] text-slate-500 flex items-center justify-between"
    >
      <span>Update check unavailable: {{ updateInfo.error }}</span>
      <button @click="loadUpdateStatus(true)" class="text-emerald-600 hover:underline font-medium">Retry</button>
    </div>

    <!-- Host identity banner -->
    <div class="np-card px-4 py-3 flex flex-wrap items-center gap-x-6 gap-y-2">
      <div class="flex items-center gap-2">
        <Server class="w-4 h-4 text-emerald-600" />
        <span class="text-sm font-bold text-slate-900">{{ telemetry?.hostname || 'localhost' }}</span>
      </div>
      <span class="text-[11px] text-slate-500">
        <span class="font-semibold text-slate-600">OS</span> {{ telemetry?.os || '—' }} · {{ telemetry?.arch || '—' }}
      </span>
      <span class="text-[11px] text-slate-500">
        <span class="font-semibold text-slate-600">Uptime</span> {{ formatUptime(telemetry?.uptime_seconds) }}
      </span>
      <span class="text-[11px] text-slate-500">
        <span class="font-semibold text-slate-600">Load</span>
        {{ (telemetry?.load_average || []).join(' / ') || '—' }}
      </span>
      <span class="text-[11px] text-slate-500">
        <span class="font-semibold text-slate-600">Booted</span>
        {{ bootTime }}
      </span>
      <NuxtLink to="/processes" class="ml-auto text-[11px] text-emerald-600 hover:underline font-medium">
        Open Process Manager →
      </NuxtLink>
    </div>

    <!-- Radial Gauges Row -->
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-4">
      <div v-for="gauge in gauges" :key="gauge.label" class="np-card p-4 flex items-center justify-between">
        <div class="min-w-0">
          <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">{{ gauge.label }}</p>
          <p class="text-xl font-bold text-slate-900 mt-1">{{ gauge.display }}</p>
          <p class="text-[11px] text-slate-500 mt-0.5 truncate" :title="gauge.sub">{{ gauge.sub }}</p>
        </div>
        <svg class="w-14 h-14 -rotate-90 shrink-0" viewBox="0 0 36 36">
          <circle cx="18" cy="18" r="15.5" fill="none" stroke="#e2e8f0" stroke-width="3" />
          <circle
            cx="18"
            cy="18"
            r="15.5"
            fill="none"
            :stroke="gauge.color"
            stroke-width="3"
            stroke-dasharray="97.4"
            :stroke-dashoffset="97.4 - (97.4 * Math.min(gauge.percent, 100)) / 100"
            stroke-linecap="round"
          />
        </svg>
      </div>
    </div>

    <!-- Resource overview cards -->
    <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
      <!-- Managed resource counts -->
      <div class="np-card p-4 lg:col-span-2">
        <div class="flex items-center justify-between mb-3">
          <h2 class="text-xs font-semibold uppercase tracking-wider text-slate-600">Managed Resources</h2>
          <span class="text-[10px] text-slate-400">Click a card to open its module</span>
        </div>
        <div v-if="!resourceCards.length" class="text-[11px] text-slate-400 py-4">
          No resource modules are readable with your current permissions.
        </div>
        <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-2.5">
          <NuxtLink
            v-for="card in resourceCards"
            :key="card.label"
            :to="card.to"
            class="p-2.5 rounded border border-slate-200 bg-slate-50 hover:border-emerald-300 hover:bg-emerald-50/40 transition-colors"
          >
            <p class="text-[10px] uppercase tracking-wider text-slate-500 truncate">{{ card.label }}</p>
            <p class="text-lg font-bold text-slate-900 leading-tight">{{ card.value }}</p>
            <p class="text-[10px] text-emerald-600 font-medium">{{ card.hint }}</p>
          </NuxtLink>
        </div>
      </div>

      <!-- Network I/O -->
      <div class="np-card p-4">
        <h2 class="text-xs font-semibold uppercase tracking-wider text-slate-600 mb-3">Network I/O (Live)</h2>
        <div class="space-y-2 text-xs">
          <div class="flex justify-between">
            <span class="text-slate-500">Total Sent</span>
            <span class="font-mono font-semibold">{{ formatBytes(telemetry?.network?.bytes_sent || 0) }}</span>
          </div>
          <div class="flex justify-between">
            <span class="text-slate-500">Total Received</span>
            <span class="font-mono font-semibold">{{ formatBytes(telemetry?.network?.bytes_recv || 0) }}</span>
          </div>
          <div class="flex justify-between border-t border-slate-100 pt-2">
            <span class="text-slate-500">Current throughput</span>
            <span class="font-mono font-semibold text-emerald-600">{{ throughput }}</span>
          </div>
        </div>
        <svg class="w-full h-24 mt-3 bg-slate-50 rounded border border-slate-200" viewBox="0 0 200 60" preserveAspectRatio="none">
          <polyline fill="none" stroke="#10b981" stroke-width="2" :points="sparklinePoints" />
        </svg>
        <p class="text-[10px] text-slate-400 mt-1">CPU load trend over the last samples</p>
      </div>
    </div>

    <!-- Process & services -->
    <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
      <!-- Top processes -->
      <div class="np-card overflow-hidden">
        <div class="px-4 py-2.5 border-b border-slate-200 flex items-center justify-between">
          <h2 class="text-xs font-semibold uppercase tracking-wider text-slate-600">Top Processes (CPU)</h2>
          <NuxtLink to="/processes" class="text-[11px] text-emerald-600 hover:underline font-medium">
            Manage all {{ dashboard?.processes?.total ?? 0 }} →
          </NuxtLink>
        </div>
        <table class="np-table">
          <thead>
            <tr><th>PID</th><th>Process</th><th>User</th><th class="text-right">CPU</th><th class="text-right">RAM</th></tr>
          </thead>
          <tbody>
            <tr v-for="p in dashboard?.processes?.top_cpu || []" :key="p.pid" class="hover:bg-slate-50/80">
              <td class="font-mono">
                <NuxtLink :to="`/processes?q=${encodeURIComponent(p.name)}`" class="text-emerald-600 hover:underline">
                  {{ p.pid }}
                </NuxtLink>
              </td>
              <td class="font-semibold">{{ p.name }}</td>
              <td>{{ p.username }}</td>
              <td class="text-right font-mono" :class="p.cpu_percent >= 20 ? 'text-amber-600 font-semibold' : ''">
                {{ p.cpu_percent }}%
              </td>
              <td class="text-right font-mono">{{ formatBytes(p.rss_bytes) }}</td>
            </tr>
            <tr v-if="!(dashboard?.processes?.top_cpu || []).length">
              <td colspan="5" class="text-center text-slate-400 py-6">No process data available.</td>
            </tr>
          </tbody>
        </table>
        <div class="px-4 py-2 border-t border-slate-200 bg-slate-50 flex items-center gap-4 text-[11px] text-slate-600">
          <span><span class="font-semibold">{{ dashboard?.processes?.total ?? 0 }}</span> processes</span>
          <span><span class="font-semibold">{{ dashboard?.processes?.threads ?? 0 }}</span> threads</span>
          <NuxtLink :to="`/processes?user=${encodeURIComponent(topUser)}`" class="text-emerald-600 hover:underline" v-if="topUser">
            Heaviest user: {{ topUser }} →
          </NuxtLink>
        </div>
      </div>

      <!-- Services -->
      <div class="np-card overflow-hidden">
        <div class="px-4 py-2.5 border-b border-slate-200 flex items-center justify-between">
          <h2 class="text-xs font-semibold uppercase tracking-wider text-slate-600">System Services (Delegated)</h2>
          <div class="flex items-center gap-2">
            <span class="text-[10px] text-slate-400">
              {{ activeServiceCount }}/{{ services.length }} active
            </span>
            <button @click="loadDashboard" class="np-btn-secondary">Refresh</button>
          </div>
        </div>
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-2.5 p-3">
          <div
            v-for="svc in services"
            :key="svc.name"
            class="p-2.5 rounded border border-slate-200 bg-slate-50 flex items-center justify-between gap-2"
          >
            <div class="min-w-0">
              <p class="text-xs font-semibold text-slate-800 truncate">{{ svc.name }}</p>
              <span
                :class="svc.status === 'active' ? 'text-emerald-600' : 'text-amber-600'"
                class="text-[11px] font-medium"
              >
                ● {{ svc.status }}
              </span>
            </div>
            <div class="flex gap-1 shrink-0">
              <NuxtLink
                :to="`/processes?q=${encodeURIComponent(svc.name)}`"
                title="Show related processes"
                class="px-1.5 py-0.5 text-[10px] bg-white border border-slate-300 rounded hover:bg-slate-100"
              >
                Procs
              </NuxtLink>
              <button
                @click="controlSvc(svc.name, 'restart')"
                class="px-1.5 py-0.5 text-[10px] bg-white border border-slate-300 rounded hover:bg-slate-100"
              >
                Restart
              </button>
              <button
                @click="controlSvc(svc.name, svc.status === 'active' ? 'stop' : 'start')"
                class="px-1.5 py-0.5 text-[10px] bg-white border border-slate-300 rounded hover:bg-slate-100"
              >
                {{ svc.status === 'active' ? 'Stop' : 'Start' }}
              </button>
            </div>
          </div>
          <div v-if="!services.length" class="text-[11px] text-slate-400 p-2">No service data available.</div>
        </div>
      </div>
    </div>

    <!-- Recent Audit Events -->
    <div class="np-card overflow-hidden">
      <div class="px-4 py-2.5 border-b border-slate-200 flex items-center justify-between">
        <h2 class="text-xs font-semibold uppercase tracking-wider text-slate-600">Recent Audit Events</h2>
        <NuxtLink to="/security" class="text-xs text-emerald-600 hover:underline">View All</NuxtLink>
      </div>
      <div class="overflow-x-auto">
        <table class="np-table">
          <thead>
            <tr>
              <th>Timestamp</th>
              <th>Actor</th>
              <th>Action</th>
              <th>Target</th>
              <th>Status</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="log in auditLogs" :key="log.id" class="hover:bg-slate-50/80">
              <td class="font-mono text-[11px]">{{ new Date(log.timestamp).toLocaleString() }}</td>
              <td>{{ log.actor_username }}</td>
              <td class="font-medium">{{ log.action }}</td>
              <td class="font-mono text-[11px]">{{ log.target_resource }}</td>
              <td>
                <span
                  class="px-1.5 py-0.5 rounded text-[10px] font-medium"
                  :class="log.status === 'success' ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700'"
                >
                  {{ log.status }}
                </span>
              </td>
            </tr>
            <tr v-if="!auditLogs.length">
              <td colspan="5" class="text-center text-slate-400 py-6">No audit events recorded yet.</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ArrowUpCircle, Server, Terminal } from 'lucide-vue-next'
import { useAuthStore } from '~/stores/auth'

const { apiFetch, wsBase } = useApi()
const auth = useAuthStore()

const telemetry = ref<any>(null)
const dashboard = ref<any>(null)
const services = ref<any[]>([])
const auditLogs = ref<any[]>([])
const cpuHistory = ref<number[]>([15, 22, 18, 25, 20, 30, 24, 19])
const updateInfo = ref<any>(null)
const updateDismissed = ref(false)
const checkingUpdate = ref(false)
const copied = ref(false)
let ws: WebSocket | null = null
let lastNetworkSample: { ts: number; sent: number; recv: number } | null = null
const throughput = ref('—')

const gauges = computed(() => {
  const t = telemetry.value
  const cpu = t?.cpu_percent ?? 0
  const mem = t?.memory?.percent ?? 0
  const swap = t?.swap?.percent ?? 0
  const disk = t?.disk?.percent ?? 0
  const load = t?.load_average?.[0] ?? 0
  const cores = t?.cpu_cores ?? 1
  return [
    { label: 'CPU Usage', display: `${cpu}%`, sub: `${cores} vCPU Cores`, percent: cpu, color: '#10b981' },
    { label: 'Memory (RAM)', display: `${mem}%`, sub: `${formatBytes(t?.memory?.used || 0)} / ${formatBytes(t?.memory?.total || 0)}`, percent: mem, color: '#3b82f6' },
    { label: 'Swap', display: `${swap}%`, sub: `${formatBytes(t?.swap?.used || 0)} / ${formatBytes(t?.swap?.total || 0)}`, percent: swap, color: '#f59e0b' },
    { label: 'Disk (/)', display: `${disk}%`, sub: `${formatBytes(t?.disk?.used || 0)} / ${formatBytes(t?.disk?.total || 0)}`, percent: disk, color: '#8b5cf6' },
    { label: 'Load Avg (1m)', display: `${load}`, sub: `Capacity: ${cores}.00`, percent: Math.min((load / cores) * 100, 100), color: '#ef4444' },
  ]
})

const resourceCards = computed(() => {
  const counts = dashboard.value?.counts || {}
  const cards: { label: string; value: number; to: string; hint: string }[] = []
  const map: [string, string, string][] = [
    ['websites', 'Websites', '/websites'],
    ['subdomains', 'Subdomains', '/websites'],
    ['databases', 'Databases', '/databases'],
    ['mail_domains', 'Mail Domains', '/mail'],
    ['mailboxes', 'Mailboxes', '/mail'],
    ['ftp_accounts', 'FTP Accounts', '/ftp'],
    ['cron_jobs', 'Cron Jobs', '/cron'],
    ['ssl_certificates', 'SSL Certs', '/ssl'],
    ['dns_zones', 'DNS Zones', '/dns'],
    ['firewall_rules', 'Firewall Rules', '/firewall'],
    ['backup_jobs', 'Backup Jobs', '/backups'],
    ['installed_apps', 'Installed Apps', '/apps'],
  ]
  for (const [key, label, to] of map) {
    if (counts[key] === undefined) continue
    cards.push({ label, value: counts[key], to, hint: 'Open module →' })
  }
  return cards
})

const activeServiceCount = computed(() => services.value.filter((s) => s.status === 'active').length)

const topUser = computed(() => {
  const procs = dashboard.value?.processes?.top_memory || []
  if (!procs.length) return ''
  const tally: Record<string, number> = {}
  for (const p of procs) tally[p.username] = (tally[p.username] || 0) + (p.rss_bytes || 0)
  return Object.entries(tally).sort((a, b) => b[1] - a[1])[0]?.[0] || ''
})

const bootTime = computed(() => {
  const uptime = telemetry.value?.uptime_seconds
  if (!uptime) return '—'
  return new Date(Date.now() - uptime * 1000).toLocaleString()
})

const sparklinePoints = computed(() => {
  return cpuHistory.value
    .map((val, idx) => `${(idx / Math.max(cpuHistory.value.length - 1, 1)) * 200},${60 - (Math.min(val, 100) / 100) * 55}`)
    .join(' ')
})

function formatBytes(bytes: number) {
  if (!bytes) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1)
  return `${(bytes / Math.pow(1024, i)).toFixed(1)} ${units[i]}`
}

function formatUptime(seconds?: number | null) {
  if (!seconds || seconds < 0) return '—'
  const days = Math.floor(seconds / 86400)
  const hours = Math.floor((seconds % 86400) / 3600)
  const mins = Math.floor((seconds % 3600) / 60)
  if (days) return `${days}d ${hours}h ${mins}m`
  if (hours) return `${hours}h ${mins}m`
  return `${mins}m`
}

function sampleThroughput() {
  const net = telemetry.value?.network
  if (!net) return
  const now = Date.now()
  if (lastNetworkSample) {
    const dt = (now - lastNetworkSample.ts) / 1000
    if (dt > 0) {
      const sent = Math.max(0, net.bytes_sent - lastNetworkSample.sent) / dt
      const recv = Math.max(0, net.bytes_recv - lastNetworkSample.recv) / dt
      throughput.value = `↓ ${formatBytes(recv)}/s · ↑ ${formatBytes(sent)}/s`
    }
  }
  lastNetworkSample = { ts: now, sent: net.bytes_sent, recv: net.bytes_recv }
}

async function loadDashboard() {
  const [d, s, a] = await Promise.all([
    apiFetch<any>('/system/dashboard'),
    apiFetch<any[]>('/system/services'),
    apiFetch<any[]>('/system/audit-logs?limit=8'),
  ])
  dashboard.value = d
  telemetry.value = d.telemetry
  services.value = s
  auditLogs.value = a
}

async function controlSvc(service: string, action: string) {
  await apiFetch('/system/services/control', { method: 'POST', body: { service, action } })
  services.value = await apiFetch<any[]>('/system/services')
}

async function loadUpdateStatus(force = false) {
  if (force) checkingUpdate.value = true
  try {
    updateInfo.value = await apiFetch<any>(`/system/updates${force ? '?force=true' : ''}`)
    if (force) {
      updateDismissed.value = false
    } else if (typeof localStorage !== 'undefined' && updateInfo.value?.latest_commit) {
      updateDismissed.value = localStorage.getItem('np_update_dismissed') === updateInfo.value.latest_commit
    }
  } catch {
    updateInfo.value = null
  } finally {
    checkingUpdate.value = false
  }
}

function dismissUpdate() {
  updateDismissed.value = true
  if (typeof localStorage !== 'undefined' && updateInfo.value?.latest_commit) {
    localStorage.setItem('np_update_dismissed', updateInfo.value.latest_commit)
  }
}

async function copyUpdateCommand() {
  if (!updateInfo.value?.update_command || !navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(updateInfo.value.update_command)
    copied.value = true
    setTimeout(() => (copied.value = false), 1500)
  } catch {
    // Clipboard permission denied; the command remains selectable in the UI.
  }
}

onMounted(async () => {
  loadUpdateStatus()
  await loadDashboard()
  sampleThroughput()
  if (auth.isAuthenticated) {
    // Cookie-authenticated socket: the JWT is never placed in the URL.
    ws = new WebSocket(`${wsBase}/system/telemetry/ws`)
    ws.onmessage = (evt) => {
      const data = JSON.parse(evt.data)
      telemetry.value = data
      cpuHistory.value = [...cpuHistory.value.slice(-19), data.cpu_percent]
      sampleThroughput()
    }
  }
})

onUnmounted(() => {
  ws?.close()
})
</script>
