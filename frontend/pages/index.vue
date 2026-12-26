<template>
  <div class="space-y-4">
    <!-- Upstream Update Notification -->
    <div
      v-if="updateInfo?.update_available && !updateDismissed"
      class="rounded-2xl border border-amber-300 bg-gradient-to-r from-amber-50 to-orange-50 p-4 shadow-sm"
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
      class="flex flex-wrap items-center justify-between gap-2 p-3 rounded-xl bg-amber-50 border border-amber-300 text-xs text-amber-950 shadow-sm"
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
      class="rounded-xl border border-slate-200 bg-white px-3 py-2 text-[11px] text-slate-500 flex items-center justify-between"
    >
      <span>Update check unavailable: {{ updateInfo.error }}</span>
      <button @click="loadUpdateStatus(true)" class="text-emerald-600 hover:underline font-medium">Retry</button>
    </div>

    <!-- Load error -->
    <div v-if="loadError" class="flex items-start gap-3 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-800">
      <AlertTriangle class="w-4 h-4 shrink-0 mt-0.5 text-rose-500" />
      <div class="flex-1">
        <p class="font-semibold">Could not refresh the dashboard</p>
        <p class="mt-0.5 text-rose-700">{{ loadError }}</p>
      </div>
      <button @click="loadDashboard(true)" class="np-btn-secondary shrink-0">Retry</button>
    </div>

    <!-- Hero header -->
    <section class="relative overflow-hidden rounded-2xl border border-slate-800 bg-gradient-to-br from-slate-950 via-slate-900 to-emerald-950 text-white shadow-xl">
      <div class="pointer-events-none absolute -right-16 -top-20 h-64 w-64 rounded-full bg-emerald-500/20 blur-3xl"></div>
      <div class="pointer-events-none absolute -bottom-24 left-1/3 h-56 w-56 rounded-full bg-sky-500/10 blur-3xl"></div>

      <div class="relative flex flex-col gap-5 p-5 sm:p-6 xl:flex-row xl:items-center xl:justify-between">
        <div class="flex items-start gap-4">
          <div class="w-12 h-12 rounded-2xl bg-gradient-to-br from-emerald-400 to-teal-600 flex items-center justify-center shadow-lg shadow-emerald-900/40 ring-1 ring-white/20 shrink-0">
            <Activity class="w-6 h-6 text-white" />
          </div>
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <p class="text-[10px] font-bold uppercase tracking-[0.18em] text-emerald-300">Live Control Plane Overview</p>
              <span
                class="inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[10px] font-semibold"
                :class="wsLive ? 'border-emerald-400/30 bg-emerald-400/10 text-emerald-300' : 'border-slate-600 bg-slate-800/70 text-slate-300'"
              >
                <span class="w-1.5 h-1.5 rounded-full" :class="wsLive ? 'bg-emerald-400 animate-pulse' : 'bg-slate-500'"></span>
                {{ wsLive ? 'Live · 2s stream' : (refreshMs ? `Polling · ${refreshMs / 1000}s` : 'Manual refresh') }}
              </span>
            </div>
            <h1 class="mt-1 text-xl sm:text-2xl font-bold tracking-tight">
              System Dashboard
            </h1>
            <p class="mt-1 text-xs text-slate-300 truncate">
              {{ telemetry?.hostname || '—' }} <span class="text-slate-500">·</span>
              {{ telemetry?.os || 'Loading host details…' }} <span class="text-slate-500">·</span> {{ telemetry?.arch || '—' }}
            </p>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <div
            class="inline-flex items-center gap-2 rounded-xl border px-3 py-2 text-xs font-semibold backdrop-blur"
            :class="healthTone.badgeDark"
          >
            <span class="w-2 h-2 rounded-full" :class="healthTone.dot"></span>
            {{ dashboard ? healthTone.label : 'Loading health…' }}
            <span v-if="dashboard && alerts.length" class="rounded-full bg-black/20 px-1.5 py-0.5 text-[10px] font-bold">{{ alerts.length }}</span>
          </div>
          <label class="inline-flex items-center gap-2 rounded-xl border border-slate-700 bg-slate-900/70 px-3 py-2 text-[11px] text-slate-300 backdrop-blur">
            <Timer class="w-3.5 h-3.5 text-slate-400" />
            <span class="hidden sm:inline">Auto refresh</span>
            <select
              v-model.number="refreshMs"
              class="bg-transparent text-slate-200 text-[11px] font-semibold focus:outline-none cursor-pointer"
              title="Dashboard refresh interval"
            >
              <option :value="10000" class="text-slate-900">10s</option>
              <option :value="30000" class="text-slate-900">30s</option>
              <option :value="60000" class="text-slate-900">60s</option>
              <option :value="0" class="text-slate-900">Manual</option>
            </select>
          </label>
          <button
            @click="loadDashboard(true)"
            :disabled="refreshing"
            class="inline-flex items-center gap-2 rounded-xl border border-emerald-400/30 bg-emerald-500/15 px-3 py-2 text-xs font-semibold text-emerald-200 hover:bg-emerald-500/25 transition-colors disabled:opacity-60"
          >
            <RefreshCw class="w-3.5 h-3.5" :class="refreshing ? 'animate-spin' : ''" />
            <span>{{ refreshing ? 'Refreshing…' : 'Refresh' }}</span>
          </button>
        </div>
      </div>

      <div class="relative grid grid-cols-2 gap-px border-t border-white/10 bg-white/10 sm:grid-cols-4">
        <div class="bg-slate-900/70 px-4 py-3 backdrop-blur">
          <p class="text-[10px] uppercase tracking-wider text-slate-400">Uptime</p>
          <p class="mt-0.5 text-sm font-semibold text-white">{{ formatUptime(telemetry?.uptime_seconds) }}</p>
        </div>
        <div class="bg-slate-900/70 px-4 py-3 backdrop-blur">
          <p class="text-[10px] uppercase tracking-wider text-slate-400">Booted</p>
          <p class="mt-0.5 text-sm font-semibold text-white truncate" :title="bootTime">{{ bootTime }}</p>
        </div>
        <div class="bg-slate-900/70 px-4 py-3 backdrop-blur">
          <p class="text-[10px] uppercase tracking-wider text-slate-400">Load Average (1 / 5 / 15m)</p>
          <p class="mt-0.5 text-sm font-semibold text-white font-mono">{{ loadSummary }}</p>
        </div>
        <div class="bg-slate-900/70 px-4 py-3 backdrop-blur">
          <p class="text-[10px] uppercase tracking-wider text-slate-400">Last Updated</p>
          <p class="mt-0.5 text-sm font-semibold text-white">{{ lastUpdatedLabel }}</p>
        </div>
      </div>
    </section>

    <!-- Live alerts -->
    <section v-if="alerts.length" class="dash-card overflow-hidden border-amber-200">
      <div class="px-4 py-3 border-b border-amber-200 bg-gradient-to-r from-amber-50 to-orange-50 flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <span class="w-7 h-7 rounded-lg bg-amber-100 text-amber-700 flex items-center justify-center">
            <AlertTriangle class="w-4 h-4" />
          </span>
          <h2 class="text-xs font-bold uppercase tracking-wider text-amber-900">
            Live Alerts
          </h2>
          <span class="rounded-full bg-white border border-amber-200 px-2 py-0.5 text-[10px] font-bold text-amber-800">{{ alerts.length }}</span>
          <span v-if="criticalAlerts" class="rounded-full bg-rose-100 px-2 py-0.5 text-[10px] font-bold text-rose-700">{{ criticalAlerts }} critical</span>
          <span v-if="warningAlerts" class="rounded-full bg-amber-100 px-2 py-0.5 text-[10px] font-bold text-amber-800">{{ warningAlerts }} warning</span>
        </div>
        <span class="text-[10px] text-amber-700">Checked {{ generatedLabel }}</span>
      </div>
      <div class="divide-y divide-slate-100">
        <div v-for="(alert, index) in alerts" :key="`${alert.title}-${index}`" class="px-4 py-2.5 flex items-center gap-3 hover:bg-amber-50/30 transition-colors">
          <span
            class="w-7 h-7 rounded-lg flex items-center justify-center shrink-0"
            :class="alert.level === 'critical' ? 'bg-rose-50 text-rose-600' : 'bg-amber-50 text-amber-600'"
          >
            <XCircle v-if="alert.level === 'critical'" class="w-4 h-4" />
            <AlertTriangle v-else class="w-4 h-4" />
          </span>
          <span
            class="px-1.5 py-0.5 rounded text-[10px] font-bold uppercase shrink-0"
            :class="alert.level === 'critical' ? 'bg-rose-100 text-rose-700' : 'bg-amber-100 text-amber-800'"
          >{{ alert.level }}</span>
          <div class="min-w-0 flex-1">
            <p class="text-[11px] font-semibold text-slate-800">{{ alert.title }}</p>
            <p class="text-[11px] text-slate-500 truncate">{{ alert.detail }}</p>
          </div>
          <NuxtLink :to="alertLink(alert.module)" class="text-[11px] text-emerald-600 hover:underline font-medium shrink-0">
            Inspect →
          </NuxtLink>
        </div>
      </div>
    </section>

    <!-- KPI cards -->
    <section class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5 gap-3">
      <div v-for="gauge in gauges" :key="gauge.key" class="dash-card p-4 group transition-all hover:shadow-md hover:-translate-y-0.5">
        <div class="flex items-start justify-between gap-2">
          <div class="min-w-0">
            <p class="text-[10px] font-bold uppercase tracking-[0.12em] text-slate-500">{{ gauge.label }}</p>
            <p class="mt-1.5 text-2xl font-bold tracking-tight text-slate-900 leading-none">{{ gauge.display }}</p>
            <p class="mt-1.5 text-[11px] text-slate-500 truncate" :title="gauge.sub">{{ gauge.sub }}</p>
          </div>
          <div class="w-9 h-9 rounded-xl flex items-center justify-center ring-1 shrink-0" :class="gauge.tileClass">
            <component :is="gauge.icon" class="w-4 h-4" />
          </div>
        </div>
        <div class="mt-3 h-1.5 rounded-full bg-slate-100 overflow-hidden">
          <div
            class="h-full rounded-full transition-all duration-700"
            :style="{ width: `${Math.min(Math.max(gauge.percent, 0), 100)}%`, backgroundColor: gauge.color }"
          ></div>
        </div>
        <div class="mt-2 flex items-center justify-between gap-2 text-[10px] text-slate-400">
          <span class="truncate">{{ gauge.footnote }}</span>
          <span class="font-mono font-semibold text-slate-500 shrink-0">{{ gauge.percentLabel }}</span>
        </div>
      </div>
    </section>

    <!-- Live performance & health -->
    <section class="grid grid-cols-1 xl:grid-cols-3 gap-4">
      <div class="dash-card p-4 sm:p-5 xl:col-span-2">
        <div class="flex flex-wrap items-center justify-between gap-2 mb-4">
          <div>
            <h2 class="text-sm font-bold text-slate-800 flex items-center gap-2">
              <ChartLine class="w-4 h-4 text-emerald-600" />
              Live Performance
            </h2>
            <p class="text-[11px] text-slate-500 mt-0.5">Rolling 60-second window · 2-second live samples</p>
          </div>
          <span class="inline-flex items-center gap-1.5 rounded-full border border-slate-200 bg-slate-50 px-2.5 py-1 text-[10px] font-medium text-slate-500">
            <span class="w-1.5 h-1.5 rounded-full" :class="wsLive ? 'bg-emerald-500 animate-pulse' : 'bg-slate-400'"></span>
            {{ wsLive ? 'WebSocket connected' : 'Waiting for live stream' }}
          </span>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
          <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3">
            <div class="flex items-center justify-between mb-2">
              <div>
                <p class="text-[11px] font-semibold text-slate-600 flex items-center gap-1.5">
                  <span class="w-2 h-2 rounded-full bg-emerald-500"></span> CPU utilisation
                </p>
                <p class="mt-0.5 text-xl font-bold text-slate-900">{{ telemetry ? `${telemetry.cpu_percent ?? 0}%` : '—' }}</p>
              </div>
              <div class="text-right text-[10px] text-slate-400 leading-relaxed">
                <p>Peak <span class="font-semibold text-slate-600">{{ cpuStats.peak }}%</span></p>
                <p>Avg <span class="font-semibold text-slate-600">{{ cpuStats.avg }}%</span></p>
              </div>
            </div>
            <div class="relative">
              <svg class="w-full h-28 rounded-lg bg-white border border-slate-200" viewBox="0 0 240 80" preserveAspectRatio="none" role="img" aria-label="CPU utilisation history">
                <defs>
                  <linearGradient id="cpuFill" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stop-color="#10b981" stop-opacity="0.35" />
                    <stop offset="100%" stop-color="#10b981" stop-opacity="0.02" />
                  </linearGradient>
                </defs>
                <line v-for="y in [16, 32, 48, 64]" :key="`cpu-${y}`" x1="0" :y1="y" x2="240" :y2="y" stroke="#e2e8f0" stroke-width="1" vector-effect="non-scaling-stroke" />
                <path :d="chartAreaPath(cpuHistory, 100)" fill="url(#cpuFill)" />
                <path :d="chartLinePath(cpuHistory, 100)" fill="none" stroke="#10b981" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke" />
                <circle v-if="cpuHistory.length === 1" :cx="chartDot(cpuHistory, 100).x" :cy="chartDot(cpuHistory, 100).y" r="2.5" fill="#10b981" />
              </svg>
              <span class="absolute left-1.5 top-1 text-[9px] text-slate-400 pointer-events-none">100%</span>
              <span class="absolute left-1.5 bottom-1 text-[9px] text-slate-400 pointer-events-none">0%</span>
              <p v-if="!cpuHistory.length" class="absolute inset-0 flex items-center justify-center text-[11px] text-slate-400">Waiting for samples…</p>
            </div>
          </div>

          <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3">
            <div class="flex items-center justify-between mb-2">
              <div>
                <p class="text-[11px] font-semibold text-slate-600 flex items-center gap-1.5">
                  <span class="w-2 h-2 rounded-full bg-blue-500"></span> Memory utilisation
                </p>
                <p class="mt-0.5 text-xl font-bold text-slate-900">{{ telemetry ? `${telemetry.memory?.percent ?? 0}%` : '—' }}</p>
              </div>
              <div class="text-right text-[10px] text-slate-400 leading-relaxed">
                <p>Peak <span class="font-semibold text-slate-600">{{ memoryStats.peak }}%</span></p>
                <p>Avg <span class="font-semibold text-slate-600">{{ memoryStats.avg }}%</span></p>
              </div>
            </div>
            <div class="relative">
              <svg class="w-full h-28 rounded-lg bg-white border border-slate-200" viewBox="0 0 240 80" preserveAspectRatio="none" role="img" aria-label="Memory utilisation history">
                <defs>
                  <linearGradient id="memFill" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stop-color="#3b82f6" stop-opacity="0.32" />
                    <stop offset="100%" stop-color="#3b82f6" stop-opacity="0.02" />
                  </linearGradient>
                </defs>
                <line v-for="y in [16, 32, 48, 64]" :key="`mem-${y}`" x1="0" :y1="y" x2="240" :y2="y" stroke="#e2e8f0" stroke-width="1" vector-effect="non-scaling-stroke" />
                <path :d="chartAreaPath(memoryHistory, 100)" fill="url(#memFill)" />
                <path :d="chartLinePath(memoryHistory, 100)" fill="none" stroke="#3b82f6" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke" />
                <circle v-if="memoryHistory.length === 1" :cx="chartDot(memoryHistory, 100).x" :cy="chartDot(memoryHistory, 100).y" r="2.5" fill="#3b82f6" />
              </svg>
              <span class="absolute left-1.5 top-1 text-[9px] text-slate-400 pointer-events-none">100%</span>
              <span class="absolute left-1.5 bottom-1 text-[9px] text-slate-400 pointer-events-none">0%</span>
              <p v-if="!memoryHistory.length" class="absolute inset-0 flex items-center justify-center text-[11px] text-slate-400">Waiting for samples…</p>
            </div>
          </div>
        </div>

        <div class="grid grid-cols-2 lg:grid-cols-4 gap-2 mt-4">
          <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-2.5">
            <p class="text-[10px] uppercase tracking-wider text-slate-400">Available RAM</p>
            <p class="mt-1 text-sm font-bold text-slate-800">{{ formatBytes(telemetry?.memory?.available || 0) }}</p>
          </div>
          <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-2.5">
            <p class="text-[10px] uppercase tracking-wider text-slate-400">CPU cores</p>
            <p class="mt-1 text-sm font-bold text-slate-800">{{ telemetry?.cpu_cores || '—' }}</p>
          </div>
          <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-2.5">
            <p class="text-[10px] uppercase tracking-wider text-slate-400">Load (5m / 15m)</p>
            <p class="mt-1 text-sm font-bold text-slate-800 font-mono">{{ loadShort }}</p>
          </div>
          <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-2.5">
            <p class="text-[10px] uppercase tracking-wider text-slate-400">Net errors in / out</p>
            <p class="mt-1 text-sm font-bold text-slate-800 font-mono">{{ telemetry?.network?.errors_in ?? 0 }} / {{ telemetry?.network?.errors_out ?? 0 }}</p>
          </div>
        </div>
      </div>

      <div class="space-y-4">
        <div class="dash-card p-4 sm:p-5">
          <div class="flex items-center justify-between mb-3">
            <h2 class="text-sm font-bold text-slate-800 flex items-center gap-2">
              <ShieldCheck class="w-4 h-4 text-emerald-600" />
              System Health
            </h2>
            <span class="text-[10px] text-slate-400">{{ generatedLabel }}</span>
          </div>
          <div class="flex items-center gap-5">
            <div class="relative w-28 h-28 shrink-0">
              <svg class="w-28 h-28 -rotate-90" viewBox="0 0 100 100">
                <circle cx="50" cy="50" r="42" fill="none" stroke="#e2e8f0" stroke-width="8" />
                <circle
                  cx="50"
                  cy="50"
                  r="42"
                  fill="none"
                  :stroke="healthTone.stroke"
                  stroke-width="8"
                  stroke-linecap="round"
                  :stroke-dasharray="HEALTH_CIRC"
                  :stroke-dashoffset="healthStrokeOffset"
                  class="transition-all duration-700"
                />
              </svg>
              <div class="absolute inset-0 flex flex-col items-center justify-center">
                <span class="text-2xl font-bold text-slate-900 leading-none">{{ healthScore ?? '—' }}</span>
                <span class="mt-0.5 text-[9px] font-semibold uppercase tracking-wider text-slate-400">Health score</span>
              </div>
            </div>
            <div class="min-w-0">
              <p class="text-sm font-bold text-slate-900">{{ healthTone.label }}</p>
              <p class="mt-1 text-[11px] text-slate-500 leading-relaxed">{{ healthTone.detail }}</p>
              <div class="mt-3 flex flex-wrap gap-1.5">
                <span class="inline-flex items-center gap-1 rounded-full bg-rose-50 border border-rose-100 px-2 py-0.5 text-[10px] font-semibold text-rose-700">
                  {{ criticalAlerts }} critical
                </span>
                <span class="inline-flex items-center gap-1 rounded-full bg-amber-50 border border-amber-100 px-2 py-0.5 text-[10px] font-semibold text-amber-700">
                  {{ warningAlerts }} warning
                </span>
              </div>
            </div>
          </div>
          <div class="grid grid-cols-2 gap-2 mt-4">
            <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-2.5">
              <p class="text-[10px] uppercase tracking-wider text-slate-400">Services</p>
              <p class="mt-1 text-sm font-bold text-slate-800">
                <template v-if="services.length">{{ activeServiceCount }}<span class="text-slate-400 font-medium"> / {{ services.length }} active</span></template>
                <template v-else>—</template>
              </p>
            </div>
            <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-2.5">
              <p class="text-[10px] uppercase tracking-wider text-slate-400">Processes</p>
              <p class="mt-1 text-sm font-bold text-slate-800">
                <template v-if="dashboard?.processes?.total">{{ dashboard.processes.total }} <span class="text-slate-400 font-medium">· {{ dashboard.processes.listening_ports }} ports</span></template>
                <template v-else>—</template>
              </p>
            </div>
          </div>
        </div>

        <div v-if="quickActions.length" class="dash-card p-4 sm:p-5">
          <div class="flex items-center justify-between mb-3">
            <h2 class="text-sm font-bold text-slate-800 flex items-center gap-2">
              <Zap class="w-4 h-4 text-amber-500" />
              Quick Actions
            </h2>
            <span class="text-[10px] text-slate-400">Shortcuts</span>
          </div>
          <div class="grid grid-cols-2 gap-2">
            <NuxtLink
              v-for="action in quickActions"
              :key="action.to"
              :to="action.to"
              class="group flex items-center gap-2 rounded-xl border border-slate-200 bg-slate-50/70 px-3 py-2 text-[11px] font-semibold text-slate-700 hover:border-emerald-300 hover:bg-emerald-50/60 hover:text-emerald-700 transition-all"
            >
              <span class="w-6 h-6 rounded-lg bg-white border border-slate-200 flex items-center justify-center group-hover:border-emerald-200" :class="action.tone">
                <component :is="action.icon" class="w-3.5 h-3.5" />
              </span>
              <span class="truncate">{{ action.label }}</span>
            </NuxtLink>
          </div>
        </div>
      </div>
    </section>

    <!-- Disks and network -->
    <section class="grid grid-cols-1 lg:grid-cols-5 gap-4">
      <div class="dash-card p-4 sm:p-5 lg:col-span-3">
        <div class="flex items-center justify-between mb-4">
          <div>
            <h2 class="text-sm font-bold text-slate-800 flex items-center gap-2">
              <HardDrive class="w-4 h-4 text-violet-600" />
              Disk Volumes
            </h2>
            <p class="text-[11px] text-slate-500 mt-0.5">Mounted filesystems with active capacity</p>
          </div>
          <NuxtLink to="/files" class="text-[11px] text-emerald-600 hover:underline font-semibold">Files →</NuxtLink>
        </div>
        <div class="space-y-3.5">
          <div v-for="disk in diskVolumes" :key="disk.mountpoint">
            <div class="flex items-center justify-between gap-3 text-[11px]">
              <div class="flex items-center gap-2 min-w-0">
                <span class="w-7 h-7 rounded-lg bg-violet-50 text-violet-600 border border-violet-100 flex items-center justify-center shrink-0">
                  <HardDrive class="w-3.5 h-3.5" />
                </span>
                <div class="min-w-0">
                  <p class="font-mono font-semibold text-slate-800 truncate">{{ disk.mountpoint }}</p>
                  <p class="text-[10px] text-slate-400 truncate" :title="`${disk.device} (${disk.fstype})`">{{ disk.device }} · {{ disk.fstype }}</p>
                </div>
              </div>
              <span class="font-mono font-bold text-xs px-2 py-0.5 rounded-full border shrink-0" :class="diskBadgeClass(disk.percent)">{{ disk.percent }}%</span>
            </div>
            <div class="h-2 mt-2 rounded-full bg-slate-100 overflow-hidden">
              <div
                class="h-full rounded-full transition-all duration-700"
                :class="disk.percent >= 90 ? 'bg-rose-500' : disk.percent >= 80 ? 'bg-amber-500' : 'bg-gradient-to-r from-violet-500 to-emerald-500'"
                :style="{ width: `${Math.min(disk.percent, 100)}%` }"
              ></div>
            </div>
            <p class="text-[10px] text-slate-400 mt-1">
              {{ formatBytes(disk.used) }} used of {{ formatBytes(disk.total) }} <span class="text-slate-300">·</span> {{ formatBytes(disk.free) }} free
            </p>
          </div>
          <p v-if="!diskVolumes.length" class="text-[11px] text-slate-400 py-4">No filesystem data available.</p>
        </div>
      </div>

      <div class="dash-card p-4 sm:p-5 lg:col-span-2">
        <div class="flex items-center justify-between mb-4">
          <div>
            <h2 class="text-sm font-bold text-slate-800 flex items-center gap-2">
              <Network class="w-4 h-4 text-sky-600" />
              Network I/O
            </h2>
            <p class="text-[11px] text-slate-500 mt-0.5">Live throughput since last sample</p>
          </div>
          <span class="inline-flex items-center gap-1.5 rounded-full border border-sky-100 bg-sky-50 px-2 py-0.5 text-[10px] font-semibold text-sky-700">
            <Wifi class="w-3 h-3" /> Live
          </span>
        </div>

        <div class="grid grid-cols-2 gap-2">
          <div class="rounded-xl border border-emerald-100 bg-emerald-50/60 p-3">
            <p class="text-[10px] uppercase tracking-wider text-emerald-700 font-semibold flex items-center gap-1">
              <ArrowDown class="w-3 h-3" /> Download
            </p>
            <p class="mt-1 text-lg font-bold text-slate-900 leading-tight">{{ netRxBytes === null ? '—' : `${formatBytes(netRxBytes)}/s` }}</p>
          </div>
          <div class="rounded-xl border border-sky-100 bg-sky-50/60 p-3">
            <p class="text-[10px] uppercase tracking-wider text-sky-700 font-semibold flex items-center gap-1">
              <ArrowUp class="w-3 h-3" /> Upload
            </p>
            <p class="mt-1 text-lg font-bold text-slate-900 leading-tight">{{ netTxBytes === null ? '—' : `${formatBytes(netTxBytes)}/s` }}</p>
          </div>
        </div>

        <div class="relative mt-3">
          <svg class="w-full h-24 rounded-lg bg-slate-50 border border-slate-200" viewBox="0 0 240 80" preserveAspectRatio="none" role="img" aria-label="Network throughput history">
            <defs>
              <linearGradient id="netFill" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stop-color="#0ea5e9" stop-opacity="0.28" />
                <stop offset="100%" stop-color="#0ea5e9" stop-opacity="0.02" />
              </linearGradient>
            </defs>
            <line v-for="y in [16, 32, 48, 64]" :key="`net-${y}`" x1="0" :y1="y" x2="240" :y2="y" stroke="#e2e8f0" stroke-width="1" vector-effect="non-scaling-stroke" />
            <path :d="chartAreaPath(netRxHistory, networkMax)" fill="url(#netFill)" />
            <path :d="chartLinePath(netRxHistory, networkMax)" fill="none" stroke="#0ea5e9" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke" />
            <path :d="chartLinePath(netTxHistory, networkMax)" fill="none" stroke="#f59e0b" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" stroke-dasharray="4 3" vector-effect="non-scaling-stroke" />
          </svg>
          <p v-if="!netRxHistory.length" class="absolute inset-0 flex items-center justify-center text-[11px] text-slate-400">Collecting throughput samples…</p>
        </div>
        <div class="flex items-center gap-4 mt-1.5 text-[10px] text-slate-400">
          <span class="inline-flex items-center gap-1"><span class="w-2 h-0.5 bg-sky-500 inline-block"></span>Download</span>
          <span class="inline-flex items-center gap-1"><span class="w-2 h-0.5 bg-amber-500 inline-block"></span>Upload</span>
          <span class="ml-auto">{{ netRxHistory.length }} samples</span>
        </div>

        <div class="grid grid-cols-2 gap-x-3 gap-y-2 mt-4 text-[11px] border-t border-slate-100 pt-3">
          <div class="flex justify-between gap-2">
            <span class="text-slate-500">Total sent</span>
            <span class="font-mono font-semibold text-slate-700">{{ formatBytes(telemetry?.network?.bytes_sent || 0) }}</span>
          </div>
          <div class="flex justify-between gap-2">
            <span class="text-slate-500">Total received</span>
            <span class="font-mono font-semibold text-slate-700">{{ formatBytes(telemetry?.network?.bytes_recv || 0) }}</span>
          </div>
          <div class="flex justify-between gap-2">
            <span class="text-slate-500">Packets out / in</span>
            <span class="font-mono font-semibold text-slate-700">{{ formatNumber(telemetry?.network?.packets_sent) }} / {{ formatNumber(telemetry?.network?.packets_recv) }}</span>
          </div>
          <div class="flex justify-between gap-2">
            <span class="text-slate-500">Errors out / in</span>
            <span class="font-mono font-semibold text-slate-700">{{ telemetry?.network?.errors_out ?? 0 }} / {{ telemetry?.network?.errors_in ?? 0 }}</span>
          </div>
        </div>
      </div>
    </section>

    <!-- Managed resources -->
    <section class="dash-card p-4 sm:p-5">
      <div class="flex flex-wrap items-center justify-between gap-2 mb-4">
        <div>
          <h2 class="text-sm font-bold text-slate-800 flex items-center gap-2">
            <Boxes class="w-4 h-4 text-emerald-600" />
            Managed Resources
          </h2>
          <p class="text-[11px] text-slate-500 mt-0.5">Inventory accessible with your current permissions — click a tile to open its module</p>
        </div>
        <span class="text-[10px] text-slate-400">{{ resourceCards.length }} modules visible</span>
      </div>
      <div v-if="!resourceCards.length" class="text-[11px] text-slate-400 py-4">
        No resource modules are readable with your current permissions.
      </div>
      <div v-else class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-6 gap-2.5">
        <NuxtLink
          v-for="card in resourceCards"
          :key="card.key"
          :to="card.to"
          class="group relative overflow-hidden rounded-xl border border-slate-200 bg-white p-3 hover:border-emerald-300 hover:shadow-md transition-all"
        >
          <div class="flex items-center justify-between">
            <div class="w-8 h-8 rounded-lg flex items-center justify-center ring-1" :class="card.tileClass">
              <component :is="card.icon" class="w-4 h-4" />
            </div>
            <ChevronRight class="w-3.5 h-3.5 text-slate-300 group-hover:text-emerald-500 group-hover:translate-x-0.5 transition-all" />
          </div>
          <p class="mt-3 text-2xl font-bold text-slate-900 leading-none">{{ card.value }}</p>
          <p class="mt-1.5 text-[11px] font-semibold text-slate-500">{{ card.label }}</p>
        </NuxtLink>
      </div>
      <div v-if="dashboard?.backups" class="mt-4 pt-3 border-t border-slate-100 flex flex-wrap items-center gap-x-4 gap-y-1.5 text-[11px] text-slate-500">
        <span class="inline-flex items-center gap-1.5">
          <Archive class="w-3.5 h-3.5 text-slate-400" />
          <span><span class="font-semibold text-slate-700">{{ dashboard.backups.enabled_jobs }}</span> / {{ dashboard.backups.jobs }} backup jobs enabled</span>
        </span>
        <span v-if="dashboard.backups.last_created_at">
          Last artifact: <span class="font-mono text-slate-700">{{ dashboard.backups.last_target || '—' }}</span>
          <span
            class="ml-1 rounded-full px-1.5 py-0.5 text-[10px] font-semibold"
            :class="dashboard.backups.last_status === 'completed' ? 'bg-emerald-50 text-emerald-700' : 'bg-amber-50 text-amber-700'"
          >{{ dashboard.backups.last_status || 'unknown' }}</span>
          <span class="ml-1 text-slate-400">{{ new Date(dashboard.backups.last_created_at).toLocaleString() }}</span>
        </span>
        <NuxtLink to="/backups" class="ml-auto text-emerald-600 hover:underline font-semibold">Backups →</NuxtLink>
      </div>
    </section>

    <!-- Websites and certificate overview -->
    <section v-if="dashboard?.websites || dashboard?.ssl" class="grid grid-cols-1 lg:grid-cols-3 gap-4">
      <div v-if="dashboard?.websites" class="dash-card overflow-hidden lg:col-span-2">
        <div class="px-4 sm:px-5 py-3 border-b border-slate-200 flex items-center justify-between gap-2">
          <div>
            <h2 class="text-sm font-bold text-slate-800 flex items-center gap-2">
              <Globe class="w-4 h-4 text-emerald-600" />
              Websites
            </h2>
            <p class="text-[11px] text-slate-500 mt-0.5">Latest hosted applications and SSL state</p>
          </div>
          <NuxtLink to="/websites" class="text-[11px] text-emerald-600 hover:underline font-semibold shrink-0">
            Manage all {{ dashboard.counts?.websites ?? dashboard.websites.length }} →
          </NuxtLink>
        </div>
        <div v-if="dashboard.websites.length" class="divide-y divide-slate-100">
          <div v-for="site in dashboard.websites" :key="site.id" class="px-4 sm:px-5 py-2.5 flex items-center gap-3 text-[11px] hover:bg-slate-50/80 transition-colors">
            <span class="w-2 h-2 rounded-full shrink-0" :class="site.status === 'active' ? 'bg-emerald-500' : 'bg-amber-500'"></span>
            <span class="w-7 h-7 rounded-lg bg-emerald-50 border border-emerald-100 text-emerald-700 flex items-center justify-center text-[10px] font-bold shrink-0">N</span>
            <div class="min-w-0 flex-1">
              <a
                :href="`${site.ssl_enabled ? 'https' : 'http'}://${site.domain}`"
                target="_blank"
                rel="noopener noreferrer"
                class="font-semibold text-slate-800 hover:text-emerald-600 truncate inline-flex items-center gap-1"
              >
                {{ site.domain }}
                <ExternalLink class="w-2.5 h-2.5 text-slate-300" />
              </a>
              <p class="text-[10px] text-slate-400 mt-0.5">Status: {{ site.status || 'unknown' }}</p>
            </div>
            <span class="px-2 py-0.5 rounded-full border border-slate-200 bg-slate-50 text-slate-600 text-[10px] font-semibold shrink-0">
              {{ runtimeLabel(site) }}
            </span>
            <span
              class="px-2 py-0.5 rounded-full border text-[10px] font-semibold shrink-0"
              :class="site.ssl_enabled && site.ssl_status === 'active' ? 'border-emerald-200 bg-emerald-50 text-emerald-700' : 'border-slate-200 bg-slate-50 text-slate-500'"
            >
              {{ site.ssl_enabled ? `SSL ${site.ssl_status}` : 'No SSL' }}
            </span>
          </div>
        </div>
        <p v-else class="text-[11px] text-slate-400 px-5 py-8 text-center">No websites have been created yet.</p>
      </div>

      <div v-if="dashboard?.ssl" class="dash-card overflow-hidden">
        <div class="px-4 sm:px-5 py-3 border-b border-slate-200 flex items-center justify-between gap-2">
          <div>
            <h2 class="text-sm font-bold text-slate-800 flex items-center gap-2">
              <KeyRound class="w-4 h-4 text-amber-500" />
              Certificates
            </h2>
            <p class="text-[11px] text-slate-500 mt-0.5">TLS validity overview</p>
          </div>
          <NuxtLink to="/ssl" class="text-[11px] text-emerald-600 hover:underline font-semibold shrink-0">SSL Manager →</NuxtLink>
        </div>
        <div class="grid grid-cols-3 gap-2 p-3">
          <div class="p-2.5 rounded-xl bg-emerald-50/70 border border-emerald-100 text-center">
            <p class="text-xl font-bold text-emerald-700 leading-none">{{ dashboard.ssl.active }}</p>
            <p class="mt-1 text-[9px] text-emerald-700 uppercase tracking-wider font-semibold">Active</p>
          </div>
          <div class="p-2.5 rounded-xl bg-amber-50/70 border border-amber-100 text-center">
            <p class="text-xl font-bold text-amber-700 leading-none">{{ dashboard.ssl.expiring_count }}</p>
            <p class="mt-1 text-[9px] text-amber-700 uppercase tracking-wider font-semibold">Due ≤ 30d</p>
          </div>
          <div class="p-2.5 rounded-xl bg-rose-50/70 border border-rose-100 text-center">
            <p class="text-xl font-bold text-rose-700 leading-none">{{ dashboard.ssl.expired_count }}</p>
            <p class="mt-1 text-[9px] text-rose-700 uppercase tracking-wider font-semibold">Expired</p>
          </div>
        </div>
        <div v-if="dashboard.ssl.expiring.length" class="divide-y divide-slate-100 border-t border-slate-100">
          <div v-for="cert in dashboard.ssl.expiring" :key="cert.id" class="px-4 sm:px-5 py-2.5 flex items-center gap-2 text-[11px]">
            <span class="w-1.5 h-1.5 rounded-full shrink-0" :class="cert.days_left < 0 ? 'bg-rose-500' : 'bg-amber-500'"></span>
            <span class="font-semibold text-slate-800 truncate">{{ cert.domain }}</span>
            <span class="ml-auto font-mono font-semibold shrink-0" :class="cert.days_left < 0 ? 'text-rose-600' : 'text-amber-600'">
              {{ cert.days_left < 0 ? `${Math.abs(cert.days_left)}d ago` : `${cert.days_left}d left` }}
            </span>
          </div>
        </div>
        <p v-else class="text-[11px] text-slate-400 px-5 py-5 text-center">No certificate expires within the next 30 days.</p>
      </div>
    </section>

    <!-- Processes and services -->
    <section class="grid grid-cols-1 xl:grid-cols-2 gap-4">
      <!-- Top processes -->
      <div v-if="auth.can('processes:read')" class="dash-card overflow-hidden">
        <div class="px-4 sm:px-5 py-3 border-b border-slate-200 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 class="text-sm font-bold text-slate-800 flex items-center gap-2">
              <Cpu class="w-4 h-4 text-emerald-600" />
              Top Processes
            </h2>
            <p class="text-[11px] text-slate-500 mt-0.5">Highest resource consumers right now</p>
          </div>
          <div class="flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 p-0.5">
            <button
              @click="processView = 'cpu'"
              class="px-2.5 py-1 rounded-md text-[10px] font-semibold transition-colors"
              :class="processView === 'cpu' ? 'bg-white text-emerald-700 shadow-sm' : 'text-slate-500 hover:text-slate-800'"
            >By CPU</button>
            <button
              @click="processView = 'memory'"
              class="px-2.5 py-1 rounded-md text-[10px] font-semibold transition-colors"
              :class="processView === 'memory' ? 'bg-white text-emerald-700 shadow-sm' : 'text-slate-500 hover:text-slate-800'"
            >By RAM</button>
          </div>
        </div>
        <div class="overflow-x-auto">
          <table class="np-table">
            <thead>
              <tr><th>PID</th><th>Process</th><th>User</th><th class="text-right">CPU</th><th class="text-right">RAM</th></tr>
            </thead>
            <tbody>
              <tr v-for="p in displayedProcesses" :key="p.pid" class="hover:bg-slate-50/80">
                <td class="font-mono">
                  <NuxtLink :to="`/processes?q=${encodeURIComponent(p.name)}`" class="text-emerald-600 hover:underline font-semibold">
                    {{ p.pid }}
                  </NuxtLink>
                </td>
                <td class="font-semibold text-slate-800">{{ p.name }}</td>
                <td class="text-slate-500">{{ p.username }}</td>
                <td class="text-right font-mono" :class="p.cpu_percent >= 20 ? 'text-amber-600 font-semibold' : ''">
                  {{ p.cpu_percent }}%
                </td>
                <td class="text-right font-mono" :title="`${p.memory_percent}% of RAM`">{{ formatBytes(p.rss_bytes) }}</td>
              </tr>
              <tr v-if="!displayedProcesses.length">
                <td colspan="5" class="text-center text-slate-400 py-6">No process data available.</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="px-4 sm:px-5 py-2.5 border-t border-slate-200 bg-slate-50/80 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-slate-600">
          <span><span class="font-semibold text-slate-800">{{ dashboard?.processes?.total ?? 0 }}</span> processes</span>
          <span><span class="font-semibold text-slate-800">{{ dashboard?.processes?.threads ?? 0 }}</span> threads</span>
          <span><span class="font-semibold text-slate-800">{{ dashboard?.processes?.listening_ports ?? 0 }}</span> listening ports</span>
          <NuxtLink :to="`/processes?user=${encodeURIComponent(topUser)}`" class="ml-auto text-emerald-600 hover:underline font-semibold" v-if="topUser">
            Heaviest user: {{ topUser }} →
          </NuxtLink>
        </div>
      </div>

      <!-- Services -->
      <div v-if="auth.can('telemetry:read')" class="dash-card overflow-hidden">
        <div class="px-4 sm:px-5 py-3 border-b border-slate-200 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 class="text-sm font-bold text-slate-800 flex items-center gap-2">
              <Server class="w-4 h-4 text-sky-600" />
              System Services
            </h2>
            <p class="text-[11px] text-slate-500 mt-0.5">{{ activeServiceCount }}/{{ services.length }} core services active</p>
          </div>
          <button @click="loadServices()" class="np-btn-secondary" title="Refresh service statuses">
            <RefreshCw class="w-3 h-3" /> Refresh
          </button>
        </div>
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-2.5 p-3">
          <div
            v-for="svc in services"
            :key="svc.name"
            class="rounded-xl border border-slate-200 bg-slate-50/60 p-2.5 flex items-center justify-between gap-2 hover:border-slate-300 transition-colors"
          >
            <div class="min-w-0">
              <p class="text-xs font-semibold text-slate-800 truncate">{{ svc.name }}</p>
              <span class="inline-flex items-center gap-1.5 mt-0.5 text-[10px] font-semibold px-1.5 py-0.5 rounded-full border" :class="serviceTone(svc.status).badge">
                <span class="w-1.5 h-1.5 rounded-full" :class="serviceTone(svc.status).dot"></span>
                {{ svc.status }}
              </span>
            </div>
            <div class="flex items-center gap-1 shrink-0">
              <NuxtLink
                :to="`/processes?q=${encodeURIComponent(svc.name)}`"
                title="Show related processes"
                class="px-1.5 py-1 text-[10px] font-medium text-slate-600 bg-white border border-slate-200 rounded-md hover:bg-slate-100"
              >Procs</NuxtLink>
              <template v-if="auth.can('settings:write')">
                <button
                  @click="controlSvc(svc.name, 'restart')"
                  :disabled="serviceBusy === `${svc.name}:restart`"
                  class="px-1.5 py-1 text-[10px] font-medium text-slate-600 bg-white border border-slate-200 rounded-md hover:bg-slate-100 disabled:opacity-50"
                >Restart</button>
                <button
                  @click="controlSvc(svc.name, svc.status === 'active' ? 'stop' : 'start')"
                  :disabled="Boolean(serviceBusy?.startsWith(`${svc.name}:`))"
                  class="px-1.5 py-1 text-[10px] font-medium text-slate-600 bg-white border border-slate-200 rounded-md hover:bg-slate-100 disabled:opacity-50"
                >{{ svc.status === 'active' ? 'Stop' : 'Start' }}</button>
              </template>
            </div>
          </div>
          <div v-if="!services.length" class="text-[11px] text-slate-400 p-3">No service data available.</div>
        </div>
      </div>
    </section>

    <!-- Recent Audit Events -->
    <section v-if="auth.can('security:read')" class="dash-card overflow-hidden">
      <div class="px-4 sm:px-5 py-3 border-b border-slate-200 flex items-center justify-between">
        <div>
          <h2 class="text-sm font-bold text-slate-800 flex items-center gap-2">
            <ListTree class="w-4 h-4 text-slate-500" />
            Recent Audit Events
          </h2>
          <p class="text-[11px] text-slate-500 mt-0.5">Latest control-plane activity</p>
        </div>
        <NuxtLink to="/security" class="text-[11px] text-emerald-600 hover:underline font-semibold">View All →</NuxtLink>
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
              <td class="font-mono text-[11px] text-slate-500">{{ new Date(log.timestamp).toLocaleString() }}</td>
              <td class="font-medium text-slate-700">{{ log.actor_username }}</td>
              <td class="font-semibold text-slate-800">{{ log.action }}</td>
              <td class="font-mono text-[11px] text-slate-500">{{ log.target_resource }}</td>
              <td>
                <span
                  class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold border"
                  :class="log.status === 'success' ? 'bg-emerald-50 text-emerald-700 border-emerald-200' : 'bg-rose-50 text-rose-700 border-rose-200'"
                >
                  <span class="w-1.5 h-1.5 rounded-full" :class="log.status === 'success' ? 'bg-emerald-500' : 'bg-rose-500'"></span>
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
    </section>

    <!-- Toast -->
    <transition name="dash-toast">
      <div
        v-if="toast"
        class="fixed bottom-5 right-5 z-50 flex items-center gap-2 rounded-xl border px-4 py-2.5 text-xs font-semibold shadow-xl"
        :class="toast.tone === 'success' ? 'border-emerald-200 bg-white text-emerald-700' : 'border-rose-200 bg-white text-rose-700'"
      >
        <CheckCircle2 v-if="toast.tone === 'success'" class="w-4 h-4" />
        <AlertTriangle v-else class="w-4 h-4" />
        <span>{{ toast.text }}</span>
      </div>
    </transition>
  </div>
</template>

<script setup lang="ts">
import {
  Activity,
  AlertTriangle,
  Archive,
  ArrowDown,
  ArrowUp,
  ArrowUpCircle,
  Boxes,
  ChartLine,
  CheckCircle2,
  ChevronRight,
  Clock,
  Cpu,
  Database,
  ExternalLink,
  FileCode2,
  Flame,
  FolderOpen,
  Gauge,
  Globe,
  HardDrive,
  KeyRound,
  Layers,
  ListTree,
  Mail,
  MemoryStick,
  Network,
  Package,
  RefreshCw,
  Server,
  ShieldCheck,
  Terminal,
  Timer,
  Wifi,
  XCircle,
  Zap,
} from 'lucide-vue-next'
import { useAuthStore } from '~/stores/auth'

const { apiFetch, wsBase } = useApi()
const auth = useAuthStore()

const telemetry = ref<any>(null)
const dashboard = ref<any>(null)
const services = ref<any[]>([])
const auditLogs = ref<any[]>([])
const cpuHistory = ref<number[]>([])
const memoryHistory = ref<number[]>([])
const netRxHistory = ref<number[]>([])
const netTxHistory = ref<number[]>([])
const netRxBytes = ref<number | null>(null)
const netTxBytes = ref<number | null>(null)
const updateInfo = ref<any>(null)
const updateDismissed = ref(false)
const checkingUpdate = ref(false)
const copied = ref(false)
const loading = ref(true)
const refreshing = ref(false)
const loadError = ref('')
const wsLive = ref(false)
const refreshMs = ref(30000)
const lastUpdated = ref<Date | null>(null)
const now = ref(Date.now())
const processView = ref<'cpu' | 'memory'>('cpu')
const serviceBusy = ref<string | null>(null)
const toast = ref<{ tone: 'success' | 'error'; text: string } | null>(null)

let ws: WebSocket | null = null
let wsReconnectTimer: ReturnType<typeof setTimeout> | null = null
let wsRetryDelay = 2000
let refreshTimer: ReturnType<typeof setInterval> | null = null
let tickTimer: ReturnType<typeof setInterval> | null = null
let toastTimer: ReturnType<typeof setTimeout> | null = null
let loadPromise: Promise<void> | null = null
let lastNetworkSample: { ts: number; sent: number; recv: number } | null = null
let lastHistoryTs = 0
let unmounted = false

const HEALTH_CIRC = 2 * Math.PI * 42

const clampPercent = (value: number) => Math.min(Math.max(Number(value) || 0, 0), 100)

function levelColor(percent: number, base: string): string {
  if (percent >= 90) return '#ef4444'
  if (percent >= 80) return '#f59e0b'
  return base
}

const gauges = computed(() => {
  const t = telemetry.value
  const cpu = clampPercent(t?.cpu_percent ?? 0)
  const mem = clampPercent(t?.memory?.percent ?? 0)
  const swap = clampPercent(t?.swap?.percent ?? 0)
  const disk = clampPercent(t?.disk?.percent ?? 0)
  const cores = Math.max(Number(t?.cpu_cores) || 1, 1)
  const load = Number(t?.load_average?.[0] ?? 0)
  const loadPercent = clampPercent((load / cores) * 100)
  const swapConfigured = Boolean(t?.swap?.total)
  return [
    {
      key: 'cpu',
      label: 'CPU Usage',
      icon: Cpu,
      tileClass: 'bg-emerald-50 text-emerald-600 ring-emerald-100',
      display: t ? `${cpu}%` : '—',
      sub: t ? `${cores} vCPU cores` : 'Loading…',
      percent: cpu,
      color: levelColor(cpu, '#10b981'),
      footnote: 'Live utilisation',
      percentLabel: t ? `${cpu}%` : '—',
    },
    {
      key: 'memory',
      label: 'Memory (RAM)',
      icon: MemoryStick,
      tileClass: 'bg-blue-50 text-blue-600 ring-blue-100',
      display: t ? `${mem}%` : '—',
      sub: t ? `${formatBytes(t?.memory?.used || 0)} / ${formatBytes(t?.memory?.total || 0)}` : 'Loading…',
      percent: mem,
      color: levelColor(mem, '#3b82f6'),
      footnote: t ? `${formatBytes(t?.memory?.available || 0)} available` : 'Available memory',
      percentLabel: t ? `${mem}%` : '—',
    },
    {
      key: 'swap',
      label: 'Swap',
      icon: Layers,
      tileClass: 'bg-amber-50 text-amber-600 ring-amber-100',
      display: swapConfigured ? `${swap}%` : '—',
      sub: swapConfigured ? `${formatBytes(t?.swap?.used || 0)} / ${formatBytes(t?.swap?.total || 0)}` : 'Not configured',
      percent: swapConfigured ? swap : 0,
      color: levelColor(swap, '#f59e0b'),
      footnote: 'Swap partition / file',
      percentLabel: swapConfigured ? `${swap}%` : '—',
    },
    {
      key: 'disk',
      label: 'Disk (/)',
      icon: HardDrive,
      tileClass: 'bg-violet-50 text-violet-600 ring-violet-100',
      display: t ? `${disk}%` : '—',
      sub: t ? `${formatBytes(t?.disk?.used || 0)} / ${formatBytes(t?.disk?.total || 0)}` : 'Loading…',
      percent: disk,
      color: levelColor(disk, '#8b5cf6'),
      footnote: 'Root filesystem',
      percentLabel: t ? `${disk}%` : '—',
    },
    {
      key: 'load',
      label: 'Load Average (1m)',
      icon: Gauge,
      tileClass: 'bg-rose-50 text-rose-600 ring-rose-100',
      display: t ? load.toFixed(2) : '—',
      sub: t ? `Capacity: ${cores}.00 cores` : 'Loading…',
      percent: loadPercent,
      color: levelColor(loadPercent, '#ef4444'),
      footnote: t ? `5m ${Number(t?.load_average?.[1] ?? 0).toFixed(2)} · 15m ${Number(t?.load_average?.[2] ?? 0).toFixed(2)}` : '1m load average',
      percentLabel: t ? `${Math.round(loadPercent)}%` : '—',
    },
  ]
})

const resourceMeta: Record<string, { label: string; to: string; icon: any; tileClass: string }> = {
  websites: { label: 'Websites', to: '/websites', icon: Globe, tileClass: 'bg-emerald-50 text-emerald-600 ring-emerald-100' },
  subdomains: { label: 'Subdomains', to: '/websites', icon: Layers, tileClass: 'bg-teal-50 text-teal-600 ring-teal-100' },
  databases: { label: 'Databases', to: '/databases', icon: Database, tileClass: 'bg-blue-50 text-blue-600 ring-blue-100' },
  mail_domains: { label: 'Mail Domains', to: '/mail', icon: Mail, tileClass: 'bg-indigo-50 text-indigo-600 ring-indigo-100' },
  mailboxes: { label: 'Mailboxes', to: '/mail', icon: Archive, tileClass: 'bg-violet-50 text-violet-600 ring-violet-100' },
  ftp_accounts: { label: 'FTP / SFTP Accounts', to: '/ftp', icon: HardDrive, tileClass: 'bg-amber-50 text-amber-600 ring-amber-100' },
  cron_jobs: { label: 'Cron Jobs', to: '/cron', icon: Clock, tileClass: 'bg-orange-50 text-orange-600 ring-orange-100' },
  ssl_certificates: { label: 'SSL Certificates', to: '/ssl', icon: KeyRound, tileClass: 'bg-emerald-50 text-emerald-600 ring-emerald-100' },
  dns_zones: { label: 'DNS Zones', to: '/dns', icon: Activity, tileClass: 'bg-sky-50 text-sky-600 ring-sky-100' },
  firewall_rules: { label: 'Firewall Rules', to: '/firewall', icon: Flame, tileClass: 'bg-rose-50 text-rose-600 ring-rose-100' },
  backup_jobs: { label: 'Backup Jobs', to: '/backups', icon: Archive, tileClass: 'bg-cyan-50 text-cyan-600 ring-cyan-100' },
  installed_apps: { label: 'Installed Apps', to: '/apps', icon: Package, tileClass: 'bg-slate-100 text-slate-600 ring-slate-200' },
}

const resourceCards = computed(() => {
  const counts = dashboard.value?.counts || {}
  return Object.entries(resourceMeta)
    .filter(([key]) => counts[key] !== undefined)
    .map(([key, meta]) => ({ key, value: counts[key], ...meta }))
})

const quickActions = computed(() => {
  const actions = [
    { label: 'Websites', to: '/websites', icon: Globe, perm: 'websites:read', tone: 'text-emerald-600' },
    { label: 'Files', to: '/files', icon: FolderOpen, perm: 'files:read', tone: 'text-violet-600' },
    { label: 'Backups', to: '/backups', icon: Archive, perm: 'backups:read', tone: 'text-cyan-600' },
    { label: 'SSL / ACME', to: '/ssl', icon: KeyRound, perm: 'ssl:read', tone: 'text-amber-600' },
    { label: 'Terminal', to: '/terminal', icon: Terminal, perm: 'terminal:execute', tone: 'text-slate-700' },
    { label: 'Processes', to: '/processes', icon: Cpu, perm: 'processes:read', tone: 'text-rose-600' },
  ]
  return actions.filter((action) => auth.can(action.perm))
})

const activeServiceCount = computed(() => services.value.filter((s) => s.status === 'active').length)
const alerts = computed<any[]>(() => dashboard.value?.alerts || [])
const criticalAlerts = computed(() => alerts.value.filter((a) => a.level === 'critical').length)
const warningAlerts = computed(() => alerts.value.filter((a) => a.level === 'warning').length)

const healthScore = computed<number | null>(() => {
  if (!dashboard.value) return null
  return Math.max(0, Math.min(100, 100 - criticalAlerts.value * 20 - warningAlerts.value * 7))
})

const healthTone = computed(() => {
  const score = healthScore.value
  if (score === null) {
    return {
      label: 'Loading health…',
      detail: 'Collecting live host metrics.',
      stroke: '#94a3b8',
      dot: 'bg-slate-400',
      badgeDark: 'border-slate-600 bg-slate-800/70 text-slate-200',
    }
  }
  if (score >= 90) {
    return {
      label: 'All systems healthy',
      detail: 'No active capacity or certificate alerts. Keep an eye on live trends below.',
      stroke: '#10b981',
      dot: 'bg-emerald-400',
      badgeDark: 'border-emerald-400/30 bg-emerald-400/10 text-emerald-200',
    }
  }
  if (score >= 70) {
    return {
      label: 'Attention recommended',
      detail: `${warningAlerts.value} warning(s) detected. Review the alerts above before they become critical.`,
      stroke: '#f59e0b',
      dot: 'bg-amber-400',
      badgeDark: 'border-amber-400/30 bg-amber-400/10 text-amber-200',
    }
  }
  return {
    label: 'Critical attention needed',
    detail: `${criticalAlerts.value} critical issue(s) require immediate attention.`,
    stroke: '#ef4444',
    dot: 'bg-rose-400',
    badgeDark: 'border-rose-400/30 bg-rose-400/10 text-rose-200',
  }
})

const healthStrokeOffset = computed(() => {
  const score = healthScore.value ?? 0
  return HEALTH_CIRC - (HEALTH_CIRC * score) / 100
})

const diskVolumes = computed<any[]>(() => {
  const disks = telemetry.value?.disks
  if (Array.isArray(disks) && disks.length) return disks
  const disk = telemetry.value?.disk
  if (!disk) return []
  return [{ device: '/', mountpoint: '/', fstype: 'root', ...disk }]
})

const networkMax = computed(() => {
  const values = [...netRxHistory.value, ...netTxHistory.value]
  return Math.max(1, ...values)
})

const generatedLabel = computed(() => {
  const raw = dashboard.value?.generated_at || telemetry.value?.collected_at
  return raw ? new Date(raw).toLocaleTimeString() : '—'
})

const lastUpdatedLabel = computed(() => {
  if (!lastUpdated.value) return '—'
  const secs = Math.max(0, Math.floor((now.value - lastUpdated.value.getTime()) / 1000))
  if (secs < 5) return 'Just now'
  if (secs < 60) return `${secs}s ago`
  return lastUpdated.value.toLocaleTimeString()
})

const loadSummary = computed(() => {
  const values = telemetry.value?.load_average || []
  if (!values.length) return '—'
  return values.map((v: number) => Number(v).toFixed(2)).join(' / ')
})

const loadShort = computed(() => {
  const values = telemetry.value?.load_average || []
  if (values.length < 3) return '—'
  return `${Number(values[1]).toFixed(2)} / ${Number(values[2]).toFixed(2)}`
})

const topUser = computed(() => {
  const procs = dashboard.value?.processes?.top_memory || []
  if (!procs.length) return ''
  const tally: Record<string, number> = {}
  for (const p of procs) tally[p.username] = (tally[p.username] || 0) + (p.rss_bytes || 0)
  return Object.entries(tally).sort((a, b) => b[1] - a[1])[0]?.[0] || ''
})

const displayedProcesses = computed<any[]>(() => {
  const procs = dashboard.value?.processes
  if (!procs) return []
  return processView.value === 'cpu' ? procs.top_cpu || [] : procs.top_memory || []
})

const bootTime = computed(() => {
  const uptime = telemetry.value?.uptime_seconds
  if (!uptime) return '—'
  return new Date(Date.now() - uptime * 1000).toLocaleString()
})

function historyStats(values: number[]) {
  if (!values.length) return { peak: '—', avg: '—' }
  const peak = Math.max(...values)
  const avg = values.reduce((sum, value) => sum + value, 0) / values.length
  return { peak: peak.toFixed(Math.max(peak % 1 === 0 ? 0 : 1, 0)), avg: avg.toFixed(1) }
}

const cpuStats = computed(() => historyStats(cpuHistory.value))
const memoryStats = computed(() => historyStats(memoryHistory.value))

const CHART_W = 240
const CHART_H = 80

function chartCoords(values: number[], max: number): [number, number][] {
  if (!values.length) return []
  const safeMax = Math.max(max, 1)
  const lastIndex = Math.max(values.length - 1, 1)
  return values.map((value, index) => {
    const clamped = Math.min(Math.max(Number(value) || 0, 0), safeMax)
    return [
      values.length === 1 ? CHART_W : (index / lastIndex) * CHART_W,
      CHART_H - 3 - (clamped / safeMax) * (CHART_H - 6),
    ]
  })
}

function chartLinePath(values: number[], max: number): string {
  const points = chartCoords(values, max)
  if (!points.length) return ''
  return points.map(([x, y], index) => `${index ? 'L' : 'M'} ${x.toFixed(1)} ${y.toFixed(1)}`).join(' ')
}

function chartAreaPath(values: number[], max: number): string {
  const points = chartCoords(values, max)
  if (!points.length) return ''
  return `${points.map(([x, y], index) => `${index ? 'L' : 'M'} ${x.toFixed(1)} ${y.toFixed(1)}`).join(' ')} L ${CHART_W} ${CHART_H} L 0 ${CHART_H} Z`
}

function chartDot(values: number[], max: number): { x: number; y: number } {
  const points = chartCoords(values, max)
  const last = points[points.length - 1]
  return last ? { x: last[0], y: last[1] } : { x: 0, y: 0 }
}

function runtimeLabel(site: any): string {
  const version = site?.runtime_version ? ` ${site.runtime_version}` : ''
  switch (site?.runtime_type) {
    case 'php': return `PHP${version}`
    case 'laravel': return `Laravel${version}`
    case 'python': return `Python${version}`
    case 'rust': return `Rust${version}`
    default: return `${site?.runtime_type || 'static'}${version}`
  }
}

function alertLink(module: string): string {
  const routes: Record<string, string> = {
    files: '/files', processes: '/processes', ssl: '/ssl', databases: '/databases',
    websites: '/websites', backups: '/backups', mail: '/mail', ftp: '/ftp',
    dns: '/dns', firewall: '/firewall', security: '/security',
  }
  return routes[module] || '/'
}

function diskBadgeClass(percent: number): string {
  if (percent >= 90) return 'border-rose-200 bg-rose-50 text-rose-700'
  if (percent >= 80) return 'border-amber-200 bg-amber-50 text-amber-700'
  return 'border-slate-200 bg-slate-50 text-slate-600'
}

function serviceTone(status: string) {
  if (status === 'active') {
    return { badge: 'border-emerald-200 bg-emerald-50 text-emerald-700', dot: 'bg-emerald-500' }
  }
  if (status === 'activating' || status === 'reloading') {
    return { badge: 'border-amber-200 bg-amber-50 text-amber-700', dot: 'bg-amber-500' }
  }
  return { badge: 'border-rose-200 bg-rose-50 text-rose-600', dot: 'bg-rose-400' }
}

function formatBytes(bytes: number) {
  if (!bytes || bytes < 0) return '0 B'
  if (bytes < 1024) return `${Math.round(bytes)} B`
  const units = ['KB', 'MB', 'GB', 'TB', 'PB']
  let value = bytes / 1024
  let index = 0
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024
    index += 1
  }
  return `${value.toFixed(value >= 100 ? 0 : 1)} ${units[index]}`
}

function formatNumber(value: unknown) {
  return Number(value || 0).toLocaleString()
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

function recordTelemetrySample(data: any) {
  const timestamp = Date.now()
  if (lastHistoryTs && timestamp - lastHistoryTs < 800) return
  lastHistoryTs = timestamp
  const cpu = Number(data?.cpu_percent ?? 0)
  const mem = Number(data?.memory?.percent ?? 0)
  cpuHistory.value = [...cpuHistory.value.slice(-29), cpu]
  memoryHistory.value = [...memoryHistory.value.slice(-29), mem]
}

function sampleThroughput() {
  const net = telemetry.value?.network
  if (!net) return
  const nowTs = Date.now()
  const sent = Number(net.bytes_sent || 0)
  const recv = Number(net.bytes_recv || 0)
  if (!lastNetworkSample) {
    lastNetworkSample = { ts: nowTs, sent, recv }
    return
  }
  const dt = (nowTs - lastNetworkSample.ts) / 1000
  if (dt < 0.5) return
  const rxRate = Math.max(0, recv - lastNetworkSample.recv) / dt
  const txRate = Math.max(0, sent - lastNetworkSample.sent) / dt
  lastNetworkSample = { ts: nowTs, sent, recv }
  netRxBytes.value = rxRate
  netTxBytes.value = txRate
  netRxHistory.value = [...netRxHistory.value.slice(-29), rxRate]
  netTxHistory.value = [...netTxHistory.value.slice(-29), txRate]
}

function showToast(tone: 'success' | 'error', text: string) {
  toast.value = { tone, text }
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => { toast.value = null }, 3200)
}

async function loadServices() {
  if (!auth.can('telemetry:read')) {
    services.value = []
    return
  }
  try {
    services.value = await apiFetch<any[]>('/system/services')
  } catch {
    services.value = []
  }
}

async function loadAuditLogs() {
  if (!auth.can('security:read')) {
    auditLogs.value = []
    return
  }
  try {
    auditLogs.value = await apiFetch<any[]>('/system/audit-logs?limit=8')
  } catch {
    auditLogs.value = []
  }
}

async function loadAuxiliary() {
  const tasks: Promise<void>[] = []
  if (auth.can('telemetry:read')) tasks.push(loadServices())
  if (auth.can('security:read')) tasks.push(loadAuditLogs())
  if (tasks.length) await Promise.all(tasks)
}

async function loadDashboard(manual = false) {
  if (loadPromise) return loadPromise
  if (manual) refreshing.value = true
  loadPromise = (async () => {
    try {
      const data = await apiFetch<any>('/system/dashboard')
      dashboard.value = data
      loadError.value = ''
      lastUpdated.value = new Date()
      if (data.telemetry && !wsLive.value) {
        telemetry.value = data.telemetry
        recordTelemetrySample(data.telemetry)
        sampleThroughput()
      }
      await loadAuxiliary()
    } catch (error: any) {
      loadError.value = error?.message || 'Unable to load dashboard data.'
    } finally {
      loading.value = false
      refreshing.value = false
      loadPromise = null
    }
  })()
  return loadPromise
}

async function controlSvc(service: string, action: string) {
  if (!auth.can('settings:write')) return
  serviceBusy.value = `${service}:${action}`
  try {
    await apiFetch('/system/services/control', { method: 'POST', body: { service, action } })
    showToast('success', `${service}: ${action} requested`)
    await loadServices()
  } catch (error: any) {
    showToast('error', error?.message || `Could not ${action} ${service}`)
  } finally {
    serviceBusy.value = null
  }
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

async function copyTextToClipboard(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== 'undefined' && window.isSecureContext && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // Fall through to the selection-based copy used on plain-HTTP panels.
  }
  if (typeof document !== 'undefined') {
    try {
      const textarea = document.createElement('textarea')
      textarea.value = text
      textarea.setAttribute('readonly', '')
      textarea.style.position = 'fixed'
      textarea.style.opacity = '0'
      document.body.appendChild(textarea)
      textarea.select()
      const ok = document.execCommand('copy')
      document.body.removeChild(textarea)
      return ok
    } catch {
      return false
    }
  }
  return false
}

async function copyUpdateCommand() {
  if (!updateInfo.value?.update_command) return
  const ok = await copyTextToClipboard(updateInfo.value.update_command)
  if (ok) {
    copied.value = true
    setTimeout(() => (copied.value = false), 1500)
  } else {
    showToast('error', 'Copy failed — select the command manually.')
  }
}

function startPolling() {
  if (refreshTimer) clearInterval(refreshTimer)
  refreshTimer = null
  if (refreshMs.value > 0) {
    refreshTimer = setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return
      loadDashboard()
    }, refreshMs.value)
  }
}

function scheduleWsReconnect() {
  if (wsReconnectTimer) clearTimeout(wsReconnectTimer)
  wsReconnectTimer = setTimeout(() => {
    if (!unmounted && auth.user && !ws) connectWs()
  }, wsRetryDelay)
  wsRetryDelay = Math.min(wsRetryDelay * 1.5, 30000)
}

function connectWs() {
  if (unmounted || !auth.user || ws) return
  try {
    ws = new WebSocket(`${wsBase}/system/telemetry/ws`)
  } catch {
    scheduleWsReconnect()
    return
  }
  ws.onopen = () => {
    wsLive.value = true
    wsRetryDelay = 2000
  }
  ws.onclose = () => {
    wsLive.value = false
    ws = null
    if (!unmounted && auth.user) scheduleWsReconnect()
  }
  ws.onerror = () => {
    ws?.close()
  }
  ws.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data)
      wsLive.value = true
      telemetry.value = data
      recordTelemetrySample(data)
      sampleThroughput()
    } catch {
      // Ignore malformed frames; the next sample overwrites the state.
    }
  }
}

function handleVisibilityChange() {
  if (typeof document === 'undefined' || document.hidden) return
  if (!refreshMs.value || !lastUpdated.value) return
  if (Date.now() - lastUpdated.value.getTime() >= refreshMs.value) {
    loadDashboard()
  }
}

watch(refreshMs, startPolling)
watch(
  () => auth.user,
  (user) => {
    if (user) {
      loadAuxiliary()
      if (!ws) connectWs()
    } else {
      if (wsReconnectTimer) clearTimeout(wsReconnectTimer)
      if (ws) {
        const socket = ws
        ws = null
        socket.close()
      }
      wsLive.value = false
    }
  },
)

onMounted(async () => {
  loadUpdateStatus()
  await loadDashboard()
  startPolling()
  tickTimer = setInterval(() => { now.value = Date.now() }, 1000)
  if (typeof document !== 'undefined') document.addEventListener('visibilitychange', handleVisibilityChange)
  if (auth.user) connectWs()
})

onUnmounted(() => {
  unmounted = true
  if (refreshTimer) clearInterval(refreshTimer)
  if (tickTimer) clearInterval(tickTimer)
  if (toastTimer) clearTimeout(toastTimer)
  if (wsReconnectTimer) clearTimeout(wsReconnectTimer)
  if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', handleVisibilityChange)
  if (ws) {
    const socket = ws
    ws = null
    socket.close()
  }
})
</script>

<style scoped>
.dash-card {
  background: #ffffff;
  border: 1px solid rgb(226 232 240 / 0.9);
  border-radius: 1rem;
  box-shadow: 0 1px 2px rgb(15 23 42 / 0.03), 0 6px 20px -12px rgb(15 23 42 / 0.12);
}

.dash-toast-enter-active,
.dash-toast-leave-active {
  transition: opacity 0.2s ease, transform 0.2s ease;
}

.dash-toast-enter-from,
.dash-toast-leave-to {
  opacity: 0;
  transform: translateY(8px);
}
</style>
