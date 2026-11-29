<template>
  <div class="space-y-4">
    <!-- Header -->
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h1 class="text-base font-bold text-slate-900">Task & Process Manager</h1>
        <p class="text-xs text-slate-500">
          Inspect running host processes, resource usage, and listening network ports.
        </p>
      </div>
      <div class="flex items-center gap-2">
        <label class="flex items-center gap-1.5 text-[11px] text-slate-600 select-none">
          <input type="checkbox" v-model="autoRefresh" class="accent-emerald-600" />
          Auto-refresh ({{ autoRefreshSeconds }}s)
        </label>
        <button @click="load" :disabled="loading" class="np-btn-secondary">
          {{ loading ? 'Loading…' : 'Refresh' }}
        </button>
      </div>
    </div>

    <!-- Summary tiles -->
    <div class="grid grid-cols-2 lg:grid-cols-4 gap-4">
      <div class="np-card p-3">
        <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">Processes</p>
        <p class="text-lg font-bold text-slate-900">{{ summary.total ?? procs.length }}</p>
        <p class="text-[11px] text-slate-500">{{ summary.threads ?? 0 }} threads</p>
      </div>
      <div class="np-card p-3">
        <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">Listening Ports</p>
        <p class="text-lg font-bold text-slate-900">{{ ports.length }}</p>
        <p class="text-[11px] text-slate-500">TCP sockets in LISTEN state</p>
      </div>
      <div class="np-card p-3">
        <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">Distinct Users</p>
        <p class="text-lg font-bold text-slate-900">{{ userOptions.length }}</p>
        <p class="text-[11px] text-slate-500 truncate">{{ userOptions.slice(0, 4).join(', ') || '—' }}</p>
      </div>
      <div class="np-card p-3">
        <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">Memory Held</p>
        <p class="text-lg font-bold text-slate-900">{{ formatBytes(totalRss) }}</p>
        <p class="text-[11px] text-slate-500">RSS across {{ procs.length }} listed processes</p>
      </div>
    </div>

    <!-- Toolbar -->
    <div class="np-card p-2.5 flex flex-wrap items-center gap-2">
      <div class="flex items-center gap-1.5">
        <Search class="w-3.5 h-3.5 text-slate-400" />
        <input
          v-model="search"
          placeholder="Filter by name, PID, user or command…"
          class="np-input w-64"
          @keyup.enter="load"
        />
      </div>
      <select v-model="userFilter" class="np-input w-40">
        <option value="">All users</option>
        <option v-for="u in userOptions" :key="u" :value="u">{{ u }}</option>
      </select>
      <select v-model="sort" class="np-input w-36">
        <option value="cpu">Sort: CPU</option>
        <option value="memory">Sort: Memory %</option>
        <option value="rss">Sort: Memory (RSS)</option>
        <option value="pid">Sort: PID</option>
        <option value="name">Sort: Name</option>
      </select>
      <button @click="order = order === 'desc' ? 'asc' : 'desc'" class="np-btn-secondary">
        {{ order === 'desc' ? 'Descending' : 'Ascending' }}
      </button>
      <button v-if="hasFilters" @click="clearFilters" class="np-btn-secondary">Clear filters</button>
      <span class="ml-auto text-[11px] text-slate-500">{{ procs.length }} shown</span>
    </div>

    <!-- Top Processes table -->
    <div class="np-card overflow-hidden">
      <div class="px-4 py-2.5 border-b border-slate-200 flex items-center justify-between">
        <h2 class="font-semibold text-xs">Top Processes</h2>
        <span class="text-[10px] text-slate-400">Click a row for full process details</span>
      </div>
      <div class="overflow-x-auto">
        <table class="np-table">
          <thead>
            <tr>
              <th>PID</th>
              <th>PPID</th>
              <th>Name</th>
              <th>User</th>
              <th>CPU %</th>
              <th>RAM %</th>
              <th>RSS</th>
              <th>Threads</th>
              <th>Ports</th>
              <th>Uptime</th>
              <th>Status</th>
              <th>Command</th>
              <th class="text-right">Action</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="p in procs"
              :key="p.pid"
              class="hover:bg-slate-50/80 cursor-pointer"
              @click="openDetail(p.pid)"
            >
              <td class="font-mono">{{ p.pid }}</td>
              <td class="font-mono text-slate-500">{{ p.ppid ?? '-' }}</td>
              <td class="font-semibold">{{ p.name }}</td>
              <td>{{ p.username }}</td>
              <td :class="cpuClass(p.cpu_percent)">{{ p.cpu_percent }}%</td>
              <td :class="memClass(p.memory_percent)">{{ p.memory_percent }}%</td>
              <td class="font-mono text-[11px]">{{ formatBytes(p.rss_bytes) }}</td>
              <td class="font-mono text-[11px]">{{ p.num_threads }}</td>
              <td class="font-mono text-[11px]">
                <span v-if="p.listening_ports?.length" class="text-emerald-700">
                  {{ p.listening_ports.join(', ') }}
                </span>
                <span v-else class="text-slate-300">—</span>
              </td>
              <td class="text-[11px] text-slate-500">{{ formatUptime(p.uptime_seconds) }}</td>
              <td>
                <span class="px-1.5 py-0.5 rounded text-[10px] font-medium" :class="statusClass(p.status)">
                  {{ p.status }}
                </span>
              </td>
              <td class="font-mono text-[10px] text-slate-500 max-w-[320px] truncate" :title="p.cmdline">
                {{ p.cmdline || '—' }}
              </td>
              <td class="text-right">
                <button
                  v-if="auth.can('processes:write')"
                  @click.stop="killProc(p)"
                  class="text-rose-600 hover:underline"
                >
                  Terminate
                </button>
                <span v-else class="text-slate-300">—</span>
              </td>
            </tr>
            <tr v-if="!procs.length && !loading">
              <td colspan="13" class="text-center text-slate-400 py-8">No processes match the current filters.</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Listening ports -->
    <div class="np-card overflow-hidden">
      <div class="px-4 py-2.5 border-b border-slate-200 flex items-center justify-between">
        <h2 class="font-semibold text-xs">Listening Network Ports</h2>
        <span class="text-[10px] text-slate-400">Processes bound to TCP sockets</span>
      </div>
      <div class="overflow-x-auto">
        <table class="np-table">
          <thead>
            <tr><th>Port</th><th>Bind IP</th><th>Family</th><th>PID</th><th>Process</th><th>User</th></tr>
          </thead>
          <tbody>
            <tr v-for="(port, idx) in ports" :key="idx" class="hover:bg-slate-50/80">
              <td class="font-mono font-semibold">{{ port.port }}</td>
              <td class="font-mono">{{ port.ip }}</td>
              <td>{{ port.family }}</td>
              <td class="font-mono">
                <button
                  v-if="port.pid"
                  @click="openDetail(port.pid)"
                  class="text-emerald-600 hover:underline font-mono"
                >
                  {{ port.pid }}
                </button>
                <span v-else>-</span>
              </td>
              <td class="font-semibold">{{ port.process || '-' }}</td>
              <td>{{ port.username || '-' }}</td>
            </tr>
            <tr v-if="!ports.length">
              <td colspan="6" class="text-center text-slate-400 py-8">No listening sockets visible to the panel service user.</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Process detail modal -->
    <div v-if="detail" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4" @click.self="detail = null">
      <div class="bg-white rounded-lg shadow-2xl w-full max-w-3xl max-h-[80vh] flex flex-col overflow-hidden">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between bg-slate-50">
          <h3 class="text-sm font-bold text-slate-800">
            Process {{ detail.pid }} — {{ detail.name }}
          </h3>
          <button @click="detail = null" class="np-btn-secondary">Close</button>
        </div>
        <div class="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
          <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
            <div v-for="kv in detailFacts" :key="kv.label" class="border border-slate-200 rounded p-2">
              <p class="text-[10px] uppercase tracking-wider text-slate-500">{{ kv.label }}</p>
              <p class="font-semibold text-slate-800 mt-0.5 break-all">{{ kv.value }}</p>
            </div>
          </div>

          <div>
            <p class="text-[11px] font-semibold text-slate-600 mb-1">Command line</p>
            <pre class="bg-slate-900 text-slate-200 p-2.5 rounded text-[11px] font-mono whitespace-pre-wrap break-all">{{ detail.cmdline || '—' }}</pre>
          </div>

          <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div>
              <p class="text-[11px] font-semibold text-slate-600 mb-1">Open files ({{ detail.open_files?.length || 0 }})</p>
              <pre class="bg-slate-50 border border-slate-200 rounded p-2 text-[10px] font-mono max-h-40 overflow-y-auto">{{ (detail.open_files || []).join('\n') || 'None visible' }}</pre>
            </div>
            <div>
              <p class="text-[11px] font-semibold text-slate-600 mb-1">Network connections ({{ detail.connections?.length || 0 }})</p>
              <pre class="bg-slate-50 border border-slate-200 rounded p-2 text-[10px] font-mono max-h-40 overflow-y-auto">{{ connectionText }}</pre>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { Search } from 'lucide-vue-next'
import { useAuthStore } from '~/stores/auth'

const auth = useAuthStore()
const { apiFetch } = useApi()
const route = useRoute()
const router = useRouter()

const procs = ref<any[]>([])
const ports = ref<any[]>([])
const summary = ref<any>({})
const detail = ref<any>(null)
const loading = ref(false)

const search = ref((route.query.q as string) || '')
const userFilter = ref((route.query.user as string) || '')
const sort = ref((route.query.sort as string) || 'cpu')
const order = ref((route.query.order as string) || 'desc')
const autoRefresh = ref(false)
const autoRefreshSeconds = 10
let refreshTimer: ReturnType<typeof setInterval> | null = null

const hasFilters = computed(() => Boolean(search.value || userFilter.value))

const totalRss = computed(() => procs.value.reduce((acc, p) => acc + (p.rss_bytes || 0), 0))

const userOptions = computed(() => {
  const set = new Set<string>()
  for (const p of procs.value) set.add(p.username)
  return Array.from(set).sort()
})

const detailFacts = computed(() => {
  const d = detail.value
  if (!d) return []
  return [
    { label: 'Status', value: d.status },
    { label: 'User', value: d.username },
    { label: 'Parent PID', value: d.ppid ?? '-' },
    { label: 'Threads', value: d.num_threads },
    { label: 'CPU %', value: `${d.cpu_percent ?? 0}%` },
    { label: 'Memory %', value: `${d.memory_percent ?? 0}%` },
    { label: 'RSS', value: formatBytes(d.rss_bytes) },
    { label: 'Virtual Size', value: formatBytes(d.vms_bytes) },
    { label: 'Open FDs', value: d.num_fds ?? '—' },
    { label: 'Nice', value: d.nice ?? '—' },
    { label: 'Executable', value: d.exe || '—' },
    { label: 'Working Dir', value: d.cwd || '—' },
    { label: 'CPU Time', value: d.cpu?.total_seconds ? `${d.cpu.total_seconds}s` : '—' },
    { label: 'Started', value: d.create_time ? new Date(d.create_time * 1000).toLocaleString() : '—' },
  ]
})

const connectionText = computed(() => {
  const conns = detail.value?.connections || []
  if (!conns.length) return 'None visible'
  return conns
    .map((c: any) => `${c.type}/${c.family} ${c.local} → ${c.remote || '-'} (${c.status})`)
    .join('\n')
})

function formatBytes(bytes: number) {
  if (!bytes) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1)
  return `${(bytes / Math.pow(1024, i)).toFixed(1)} ${units[i]}`
}

function formatUptime(seconds?: number | null) {
  if (!seconds || seconds < 0) return '-'
  const days = Math.floor(seconds / 86400)
  const hours = Math.floor((seconds % 86400) / 3600)
  const mins = Math.floor((seconds % 3600) / 60)
  if (days) return `${days}d ${hours}h`
  if (hours) return `${hours}h ${mins}m`
  if (mins) return `${mins}m`
  return `${seconds}s`
}

function cpuClass(v: number) {
  if (v >= 50) return 'text-rose-600 font-semibold'
  if (v >= 20) return 'text-amber-600 font-semibold'
  return 'text-slate-700'
}

function memClass(v: number) {
  if (v >= 20) return 'text-rose-600 font-semibold'
  if (v >= 5) return 'text-amber-600 font-semibold'
  return 'text-slate-700'
}

function statusClass(status: string) {
  if (status === 'running') return 'bg-emerald-50 text-emerald-700'
  if (status === 'sleeping' || status === 'idle') return 'bg-slate-100 text-slate-600'
  if (status === 'zombie') return 'bg-amber-50 text-amber-700'
  return 'bg-slate-100 text-slate-600'
}

async function load() {
  loading.value = true
  try {
    const params = new URLSearchParams()
    params.set('limit', '200')
    params.set('sort', sort.value)
    params.set('order', order.value)
    if (search.value.trim()) params.set('search', search.value.trim())
    if (userFilter.value) params.set('user', userFilter.value)

    const [p, po, s] = await Promise.all([
      apiFetch<any[]>(`/processes?${params.toString()}`),
      apiFetch<any[]>('/processes/ports'),
      apiFetch<any>('/processes/summary'),
    ])
    procs.value = p
    ports.value = po
    summary.value = s
  } finally {
    loading.value = false
  }
}

async function openDetail(pid: number) {
  try {
    detail.value = await apiFetch<any>(`/processes/${pid}`)
  } catch {
    detail.value = null
  }
}

async function killProc(p: any) {
  if (!confirm(`Terminate ${p.name} (PID ${p.pid})?`)) return
  await apiFetch(`/processes/${p.pid}/kill`, { method: 'POST' })
  await load()
}

function clearFilters() {
  search.value = ''
  userFilter.value = ''
}

function syncQuery() {
  const q: Record<string, string> = {}
  if (search.value.trim()) q.q = search.value.trim()
  if (userFilter.value) q.user = userFilter.value
  if (sort.value !== 'cpu') q.sort = sort.value
  if (order.value !== 'desc') q.order = order.value
  router.replace({ query: q })
}

watch([search, userFilter, sort, order], () => {
  syncQuery()
  load()
})

watch(autoRefresh, (enabled) => {
  if (refreshTimer) {
    clearInterval(refreshTimer)
    refreshTimer = null
  }
  if (enabled) refreshTimer = setInterval(load, autoRefreshSeconds * 1000)
})

onMounted(load)
onUnmounted(() => {
  if (refreshTimer) clearInterval(refreshTimer)
})
</script>
