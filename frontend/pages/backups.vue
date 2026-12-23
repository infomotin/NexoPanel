<template>
  <div class="space-y-4 text-xs">
    <!-- ===================== Header ===================== -->
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div>
        <div class="flex items-center gap-2">
          <h1 class="text-base font-bold text-slate-900">Backups</h1>
          <span
            v-if="overview"
            class="px-1.5 py-0.5 rounded text-[9px] font-semibold border"
            :class="overview.counts.failed > 0
              ? 'bg-amber-50 text-amber-700 border-amber-200'
              : 'bg-emerald-50 text-emerald-700 border-emerald-200'"
          >
            {{ overview.counts.failed > 0 ? `${overview.counts.failed} failed` : 'Healthy' }}
          </span>
        </div>
        <p class="text-xs text-slate-500 mt-0.5">
          Manual and scheduled backups of websites, databases and mail directories, with verified restore.
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <NuxtLink to="/settings" class="np-btn-secondary">
          <Settings class="w-3.5 h-3.5" /> Storage settings
        </NuxtLink>
        <button class="np-btn-secondary" :disabled="loading" @click="load">
          <RefreshCw :class="{ 'animate-spin': loading }" class="w-3.5 h-3.5" /> Refresh
        </button>
        <button
          v-if="auth.can('backups:write')"
          class="np-btn-primary"
          @click="openRunModal()"
        >
          <Plus class="w-3.5 h-3.5" /> Run Backup Now
        </button>
      </div>
    </div>

    <!-- ===================== Tabs ===================== -->
    <div class="flex items-center gap-1 border-b border-slate-200 overflow-x-auto">
      <button
        v-for="tab in tabs"
        :key="tab.key"
        @click="activeTab = tab.key"
        :class="activeTab === tab.key
          ? 'border-emerald-600 text-emerald-700 bg-emerald-50/50'
          : 'border-transparent text-slate-500 hover:text-slate-800'"
        class="px-3 py-2 text-xs font-medium border-b-2 -mb-px transition-colors flex items-center gap-1.5 whitespace-nowrap"
      >
        <component :is="tab.icon" class="w-3.5 h-3.5" />
        {{ tab.label }}
        <span v-if="tab.count !== undefined" class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 text-[10px]">
          {{ tab.count }}
        </span>
      </button>
    </div>

    <!-- ===================== Banners ===================== -->
    <div v-if="notice" class="px-3 py-2 rounded bg-emerald-50 border border-emerald-200 text-emerald-700 text-xs flex items-start gap-2">
      <CheckCircle2 class="w-4 h-4 shrink-0 mt-px" />
      <span class="flex-1 whitespace-pre-wrap">{{ notice }}</span>
      <button @click="notice = ''" class="text-emerald-600 hover:text-emerald-800"><X class="w-3.5 h-3.5" /></button>
    </div>
    <div v-if="error" class="px-3 py-2 rounded bg-rose-50 border border-rose-200 text-rose-700 text-xs flex items-start gap-2">
      <AlertTriangle class="w-4 h-4 shrink-0 mt-px" />
      <span class="flex-1 whitespace-pre-wrap">{{ error }}</span>
      <button @click="error = ''" class="text-rose-500 hover:text-rose-700"><X class="w-3.5 h-3.5" /></button>
    </div>

    <!-- ===================== OVERVIEW ===================== -->
    <div v-if="activeTab === 'overview'" class="space-y-4">
      <div class="np-card overflow-hidden">
        <div class="grid grid-cols-2 lg:grid-cols-5 gap-px bg-slate-200">
          <div v-for="card in overviewCards" :key="card.label" class="bg-white p-3.5 flex items-start gap-3">
            <div class="w-8 h-8 rounded-lg flex items-center justify-center shrink-0 border" :class="card.tone">
              <component :is="card.icon" class="w-4 h-4" />
            </div>
            <div class="min-w-0">
              <div class="text-[10px] font-medium text-slate-500 uppercase tracking-wide">{{ card.label }}</div>
              <div class="text-base font-bold text-slate-900 truncate">{{ card.value }}</div>
              <div class="text-[10px] text-slate-400 truncate" :title="card.hint">{{ card.hint }}</div>
            </div>
          </div>
        </div>
      </div>

      <div class="grid grid-cols-1 xl:grid-cols-3 gap-4">
        <!-- Recent backups -->
        <div class="np-card overflow-hidden xl:col-span-2">
          <div class="px-4 py-3 border-b border-slate-200 bg-slate-50/60 flex items-center justify-between">
            <div class="flex items-center gap-2">
              <h2 class="text-xs font-bold text-slate-800">Recent backups</h2>
              <span class="text-[10px] text-slate-500">{{ manifests.length }} in total</span>
            </div>
            <button class="text-[11px] text-emerald-600 hover:text-emerald-800" @click="activeTab = 'history'">
              View all history
            </button>
          </div>
          <div class="overflow-x-auto">
            <table class="np-table min-w-[640px]">
              <thead>
                <tr>
                  <th>Target</th>
                  <th>Type</th>
                  <th>Status</th>
                  <th>Size</th>
                  <th>Created</th>
                  <th class="text-right">Actions</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="m in manifests.slice(0, 6)" :key="m.id" class="hover:bg-slate-50/80">
                  <td>
                    <div class="font-mono font-semibold text-slate-800">{{ m.target_identifier }}</div>
                    <div class="text-[10px] text-slate-400">{{ m.job_name || 'Manual backup' }}</div>
                  </td>
                  <td>
                    <span class="inline-flex items-center gap-1 text-[10px] font-semibold text-slate-600">
                      <component :is="typeIcon(m.target_type)" class="w-3 h-3" />
                      {{ m.target_type_label }}
                    </span>
                  </td>
                  <td>
                    <span
                      class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-semibold border"
                      :class="m.status === 'completed'
                        ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                        : 'bg-rose-50 text-rose-700 border-rose-200'"
                      :title="m.error_message || ''"
                    >
                      <span class="w-1.5 h-1.5 rounded-full" :class="m.status === 'completed' ? 'bg-emerald-500' : 'bg-rose-500'"></span>
                      {{ m.status === 'completed' ? 'Completed' : 'Failed' }}
                    </span>
                  </td>
                  <td class="tabular-nums">{{ formatBytes(m.size_bytes) }}</td>
                  <td class="text-[11px] text-slate-500">{{ formatDate(m.created_at) }}</td>
                  <td class="text-right whitespace-nowrap">
                    <div class="inline-flex items-center gap-1">
                      <button
                        v-if="auth.can('backups:restore') && m.status === 'completed' && m.file_exists"
                        class="p-1 rounded text-emerald-600 hover:bg-emerald-50"
                        title="Restore backup"
                        :disabled="busyKey === `restore-${m.id}`"
                        @click="askRestore(m)"
                      >
                        <RotateCcw class="w-3.5 h-3.5" />
                      </button>
                      <button
                        v-if="m.file_exists"
                        class="p-1 rounded text-slate-600 hover:bg-slate-100"
                        title="Download archive"
                        @click="downloadBackup(m)"
                      >
                        <Download class="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </td>
                </tr>
                <tr v-if="!manifests.length">
                  <td colspan="6" class="py-8 text-center text-slate-400">
                    No backups yet. Use <strong>Run Backup Now</strong> to create the first archive.
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <div class="space-y-4">
          <!-- Storage card -->
          <div class="np-card p-4 space-y-3">
            <div class="flex items-center justify-between border-b border-slate-200 pb-2">
              <div class="flex items-center gap-1.5 font-bold text-slate-800">
                <HardDrive class="w-3.5 h-3.5 text-emerald-600" />
                <span>Storage &amp; retention</span>
              </div>
              <span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 text-[10px] font-mono">
                {{ overview?.storage?.provider || 'local' }}
              </span>
            </div>
            <div class="space-y-1">
              <div class="flex items-center justify-between text-[11px]">
                <span class="text-slate-500">Backup directory</span>
                <span class="font-mono text-slate-700 truncate ml-2 max-w-[190px]" :title="overview?.storage?.path">
                  {{ overview?.storage?.path || '-' }}
                </span>
              </div>
              <div class="flex items-center justify-between text-[11px]">
                <span class="text-slate-500">Archives</span>
                <span class="tabular-nums text-slate-700">{{ formatBytes(overview?.storage?.backup_bytes || 0) }}</span>
              </div>
              <div class="flex items-center justify-between text-[11px]">
                <span class="text-slate-500">Disk usage</span>
                <span class="tabular-nums text-slate-700">
                  {{ formatBytes(overview?.storage?.used_bytes || 0) }} / {{ formatBytes(overview?.storage?.total_bytes || 0) }}
                </span>
              </div>
            </div>
            <div class="w-full h-1.5 rounded-full bg-slate-100 overflow-hidden">
              <div
                class="h-full rounded-full transition-all"
                :class="diskPercent > 90 ? 'bg-rose-500' : diskPercent > 75 ? 'bg-amber-500' : 'bg-emerald-500'"
                :style="{ width: `${Math.min(100, diskPercent)}%` }"
              ></div>
            </div>
            <div class="flex items-center justify-between text-[11px] pt-1">
              <span class="text-slate-500">
                Retention:
                <strong class="text-slate-700">{{ overview?.retention?.days ?? 14 }} days</strong>
                <span v-if="overview?.retention?.expired_count" class="text-amber-600 ml-1">
                  ({{ overview.retention.expired_count }} expired)
                </span>
              </span>
            </div>
            <button
              v-if="auth.can('backups:write')"
              class="np-btn-secondary w-full justify-center"
              :disabled="pruning"
              @click="askPrune"
            >
              <Trash2 class="w-3.5 h-3.5" />
              {{ pruning ? 'Pruning...' : 'Apply retention policy' }}
            </button>
          </div>

          <!-- Scheduled jobs summary -->
          <div class="np-card p-4 space-y-2.5">
            <div class="flex items-center justify-between border-b border-slate-200 pb-2">
              <div class="flex items-center gap-1.5 font-bold text-slate-800">
                <CalendarClock class="w-3.5 h-3.5 text-emerald-600" />
                <span>Scheduled jobs</span>
              </div>
              <button class="text-[11px] text-emerald-600 hover:text-emerald-800" @click="activeTab = 'jobs'">
                Manage
              </button>
            </div>
            <div v-if="jobs.length" class="space-y-1.5">
              <div
                v-for="j in jobs.slice(0, 4)"
                :key="j.id"
                class="flex items-center justify-between gap-2 rounded border border-slate-200 bg-slate-50/60 px-2 py-1.5"
              >
                <div class="min-w-0">
                  <div class="font-semibold text-slate-800 truncate">{{ j.name }}</div>
                  <div class="text-[10px] text-slate-500 font-mono truncate">{{ j.cron_expression || 'Manual only' }}</div>
                </div>
                <span
                  class="px-1.5 py-0.5 rounded text-[10px] font-semibold border shrink-0"
                  :class="j.is_enabled
                    ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                    : 'bg-slate-100 text-slate-500 border-slate-200'"
                >{{ j.is_enabled ? 'Active' : 'Paused' }}</span>
              </div>
            </div>
            <div v-else class="text-[11px] text-slate-400 py-2 text-center">
              No scheduled jobs yet.
            </div>
          </div>
        </div>
      </div>

      <!-- Protected resources -->
      <div class="np-card overflow-hidden">
        <div class="px-4 py-3 border-b border-slate-200 bg-slate-50/60 flex items-center justify-between">
          <div class="flex items-center gap-2">
            <h2 class="text-xs font-bold text-slate-800">Backup targets</h2>
            <span class="text-[10px] text-slate-500">Click a target to back it up now</span>
          </div>
        </div>
        <div class="grid grid-cols-1 md:grid-cols-3 gap-px bg-slate-200">
          <div class="bg-white p-4">
            <div class="flex items-center justify-between mb-2">
              <span class="font-semibold text-slate-700 flex items-center gap-1.5">
                <Globe class="w-3.5 h-3.5 text-blue-600" /> Website roots
              </span>
              <span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 text-[10px]">{{ targets.websites.length }}</span>
            </div>
            <div class="flex flex-wrap gap-1.5 max-h-28 overflow-y-auto">
              <button
                v-for="t in targets.websites.slice(0, 16)"
                :key="t.identifier"
                :disabled="!auth.can('backups:write')"
                class="px-2 py-0.5 rounded border border-slate-200 bg-slate-50 hover:bg-emerald-50 hover:border-emerald-200 hover:text-emerald-700 font-mono text-[10px] text-slate-600 disabled:opacity-60"
                :title="t.label"
                @click="openRunModal('website', t.identifier)"
              >{{ t.identifier }}</button>
              <button
                v-if="targets.websites.length > 16"
                class="px-2 py-0.5 rounded border border-slate-200 bg-slate-50 text-[10px] text-slate-500"
                @click="openRunModal('website')"
              >+{{ targets.websites.length - 16 }} more</button>
              <span v-if="!targets.websites.length" class="text-[11px] text-slate-400">No website directories found.</span>
            </div>
          </div>

          <div class="bg-white p-4">
            <div class="flex items-center justify-between mb-2">
              <span class="font-semibold text-slate-700 flex items-center gap-1.5">
                <Database class="w-3.5 h-3.5 text-violet-600" /> Databases
              </span>
              <span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 text-[10px]">{{ targets.databases.length }}</span>
            </div>
            <div class="flex flex-wrap gap-1.5 max-h-28 overflow-y-auto">
              <button
                v-for="t in targets.databases.slice(0, 16)"
                :key="t.identifier"
                :disabled="!auth.can('backups:write')"
                class="px-2 py-0.5 rounded border border-slate-200 bg-slate-50 hover:bg-emerald-50 hover:border-emerald-200 hover:text-emerald-700 font-mono text-[10px] text-slate-600 disabled:opacity-60"
                :title="t.label"
                @click="openRunModal('database', t.identifier)"
              >{{ t.identifier }}</button>
              <button
                v-if="targets.databases.length > 16"
                class="px-2 py-0.5 rounded border border-slate-200 bg-slate-50 text-[10px] text-slate-500"
                @click="openRunModal('database')"
              >+{{ targets.databases.length - 16 }} more</button>
              <span v-if="!targets.databases.length" class="text-[11px] text-slate-400">No managed databases found.</span>
            </div>
          </div>

          <div class="bg-white p-4">
            <div class="flex items-center justify-between mb-2">
              <span class="font-semibold text-slate-700 flex items-center gap-1.5">
                <Mail class="w-3.5 h-3.5 text-amber-600" /> Mail directories
              </span>
              <span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 text-[10px]">{{ targets.mail.length }}</span>
            </div>
            <div class="flex flex-wrap gap-1.5 max-h-28 overflow-y-auto">
              <button
                v-for="t in targets.mail.slice(0, 16)"
                :key="t.identifier"
                :disabled="!auth.can('backups:write')"
                class="px-2 py-0.5 rounded border border-slate-200 bg-slate-50 hover:bg-emerald-50 hover:border-emerald-200 hover:text-emerald-700 font-mono text-[10px] text-slate-600 disabled:opacity-60"
                :title="t.label"
                @click="openRunModal('mail', t.identifier)"
              >{{ t.identifier }}</button>
              <button
                v-if="targets.mail.length > 16"
                class="px-2 py-0.5 rounded border border-slate-200 bg-slate-50 text-[10px] text-slate-500"
                @click="openRunModal('mail')"
              >+{{ targets.mail.length - 16 }} more</button>
              <span v-if="!targets.mail.length" class="text-[11px] text-slate-400">No mail domains found.</span>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- ===================== HISTORY ===================== -->
    <div v-else-if="activeTab === 'history'" class="space-y-3">
      <div class="np-card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 bg-slate-50/60">
          <div class="flex items-center gap-2">
            <h2 class="text-xs font-bold text-slate-800">Backup history</h2>
            <span class="text-[10px] text-slate-500">
              {{ filteredHistory.length }} of {{ manifests.length }} archive{{ manifests.length === 1 ? '' : 's' }}
            </span>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <select v-model="historyType" class="np-input w-32 !py-1">
              <option value="">All types</option>
              <option value="website">Website</option>
              <option value="database">Database</option>
              <option value="mail">Mail</option>
            </select>
            <select v-model="historyStatus" class="np-input w-32 !py-1">
              <option value="">All statuses</option>
              <option value="completed">Completed</option>
              <option value="failed">Failed</option>
            </select>
            <div class="relative">
              <Search class="w-3.5 h-3.5 absolute left-2 top-1/2 -translate-y-1/2 text-slate-400" />
              <input v-model="historySearch" placeholder="Target, job or status" class="np-input w-52 !py-1 pl-7" />
            </div>
            <button
              v-if="auth.can('backups:write')"
              class="np-btn-primary"
              @click="openRunModal()"
            >
              <Plus class="w-3.5 h-3.5" /> Run Backup Now
            </button>
          </div>
        </div>

        <div class="overflow-x-auto">
          <table class="np-table min-w-[980px]">
            <thead>
              <tr>
                <th>Type</th>
                <th>Target</th>
                <th>Source</th>
                <th>Status</th>
                <th>Size</th>
                <th>Created</th>
                <th>Integrity</th>
                <th class="text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="m in paginatedHistory" :key="m.id" class="hover:bg-slate-50/80">
                <td>
                  <span class="inline-flex items-center gap-1.5 text-[11px] font-semibold text-slate-700">
                    <component :is="typeIcon(m.target_type)" class="w-3.5 h-3.5 text-slate-500" />
                    {{ m.target_type_label }}
                  </span>
                </td>
                <td>
                  <div class="font-mono font-semibold text-slate-800">{{ m.target_identifier }}</div>
                  <div class="text-[10px] text-slate-400 font-mono truncate max-w-[240px]" :title="m.filename">
                    {{ m.filename || 'No archive file' }}
                  </div>
                </td>
                <td class="text-[11px] text-slate-600">{{ m.job_name || 'Manual' }}</td>
                <td>
                  <span
                    class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-semibold border"
                    :class="m.status === 'completed'
                      ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                      : 'bg-rose-50 text-rose-700 border-rose-200'"
                    :title="m.error_message || ''"
                  >
                    <span class="w-1.5 h-1.5 rounded-full" :class="m.status === 'completed' ? 'bg-emerald-500' : 'bg-rose-500'"></span>
                    {{ m.status === 'completed' ? 'Completed' : 'Failed' }}
                  </span>
                  <div v-if="m.error_message" class="text-[10px] text-rose-500 mt-0.5 max-w-[180px] truncate" :title="m.error_message">
                    {{ m.error_message }}
                  </div>
                </td>
                <td class="tabular-nums whitespace-nowrap">{{ formatBytes(m.size_bytes) }}</td>
                <td class="text-[11px] text-slate-500 whitespace-nowrap">{{ formatDate(m.created_at) }}</td>
                <td>
                  <span
                    v-if="verifyMap[m.id]"
                    class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-semibold border"
                    :class="verifyMap[m.id].valid
                      ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                      : 'bg-rose-50 text-rose-700 border-rose-200'"
                    :title="verifyMap[m.id].detail"
                  >
                    <ShieldCheck v-if="verifyMap[m.id].valid" class="w-3 h-3" />
                    <AlertTriangle v-else class="w-3 h-3" />
                    {{ verifyMap[m.id].valid ? 'Verified' : 'Invalid' }}
                  </span>
                  <span v-else class="text-[10px] text-slate-400" :title="m.checksum_sha256">
                    {{ m.checksum_sha256 ? `${m.checksum_sha256.slice(0, 10)}…` : 'No checksum' }}
                  </span>
                </td>
                <td class="text-right whitespace-nowrap">
                  <div class="inline-flex items-center justify-end gap-1">
                    <button
                      v-if="auth.can('backups:restore') && m.status === 'completed' && m.file_exists"
                      class="p-1 rounded text-emerald-600 hover:bg-emerald-50 disabled:opacity-40"
                      title="Restore from this backup"
                      :disabled="busyKey === `restore-${m.id}`"
                      @click="askRestore(m)"
                    >
                      <RotateCcw :class="{ 'animate-spin': busyKey === `restore-${m.id}` }" class="w-3.5 h-3.5" />
                    </button>
                    <button
                      v-if="auth.can('backups:restore') && m.status === 'completed'"
                      class="p-1 rounded text-blue-600 hover:bg-blue-50 disabled:opacity-40"
                      title="Verify checksum and archive contents"
                      :disabled="busyKey === `verify-${m.id}`"
                      @click="verifyManifest(m)"
                    >
                      <ShieldCheck :class="{ 'animate-pulse': busyKey === `verify-${m.id}` }" class="w-3.5 h-3.5" />
                    </button>
                    <button
                      v-if="m.file_exists"
                      class="p-1 rounded text-slate-600 hover:bg-slate-100"
                      title="Download archive"
                      @click="downloadBackup(m)"
                    >
                      <Download class="w-3.5 h-3.5" />
                    </button>
                    <button
                      v-if="auth.can('backups:write')"
                      class="p-1 rounded text-rose-500 hover:bg-rose-50 disabled:opacity-40"
                      title="Delete backup and archive"
                      :disabled="busyKey === `delete-${m.id}`"
                      @click="askDeleteManifest(m)"
                    >
                      <Trash2 class="w-3.5 h-3.5" />
                    </button>
                  </div>
                </td>
              </tr>
              <tr v-if="!filteredHistory.length">
                <td colspan="8" class="py-10 text-center text-slate-400">
                  {{ manifests.length ? 'No backup matches the current filters.' : 'No backups have been created yet.' }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div
          v-if="filteredHistory.length"
          class="flex flex-wrap items-center justify-between gap-2 px-4 py-2.5 border-t border-slate-200 text-[11px] text-slate-600"
        >
          <span>Showing {{ (historyPage - 1) * historyPageSize + 1 }}–{{ Math.min(historyPage * historyPageSize, filteredHistory.length) }} of {{ filteredHistory.length }}</span>
          <div class="flex items-center gap-2">
            <button
              class="px-2 py-0.5 border border-slate-300 rounded disabled:opacity-40"
              :disabled="historyPage === 1"
              @click="historyPage = Math.max(1, historyPage - 1)"
            >&lt;</button>
            <span class="px-2 py-0.5 border border-emerald-600 text-emerald-600 font-semibold rounded bg-emerald-50">{{ historyPage }}</span>
            <button
              class="px-2 py-0.5 border border-slate-300 rounded disabled:opacity-40"
              :disabled="historyPage >= historyTotalPages"
              @click="historyPage = Math.min(historyTotalPages, historyPage + 1)"
            >&gt;</button>
          </div>
        </div>
      </div>
    </div>

    <!-- ===================== SCHEDULED JOBS ===================== -->
    <div v-else-if="activeTab === 'jobs'" class="space-y-3">
      <div class="np-card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 bg-slate-50/60">
          <div class="flex items-center gap-2">
            <h2 class="text-xs font-bold text-slate-800">Scheduled backup jobs</h2>
            <span class="text-[10px] text-slate-500">
              {{ jobs.length }} job{{ jobs.length === 1 ? '' : 's' }} ·
              {{ jobs.filter((j) => j.is_enabled).length }} active
            </span>
          </div>
          <button
            v-if="auth.can('backups:write')"
            class="np-btn-primary"
            @click="openJobModal()"
          >
            <Plus class="w-3.5 h-3.5" /> New scheduled job
          </button>
        </div>

        <div class="overflow-x-auto">
          <table class="np-table min-w-[900px]">
            <thead>
              <tr>
                <th>Name</th>
                <th>Target</th>
                <th>Schedule</th>
                <th class="text-center">Retention</th>
                <th>Status</th>
                <th>Last run</th>
                <th class="text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="j in jobs" :key="j.id" class="hover:bg-slate-50/80">
                <td>
                  <div class="font-semibold text-slate-800">{{ j.name }}</div>
                  <div class="text-[10px] text-slate-400">{{ j.backup_count }} backup{{ j.backup_count === 1 ? '' : 's' }} kept/recorded</div>
                </td>
                <td>
                  <span class="inline-flex items-center gap-1.5 text-[11px] text-slate-700">
                    <component :is="typeIcon(j.target_type)" class="w-3.5 h-3.5 text-slate-500" />
                    {{ j.target_type_label }}
                  </span>
                  <div class="font-mono text-[11px] text-slate-600 mt-0.5">{{ j.target_identifier }}</div>
                </td>
                <td>
                  <div class="text-[11px] text-slate-700">{{ describeCron(j.cron_expression) }}</div>
                  <div class="font-mono text-[10px] text-slate-400">{{ j.cron_expression || 'Manual only' }}</div>
                </td>
                <td class="text-center tabular-nums">
                  {{ j.retention_count }} <span class="text-slate-400">copies</span>
                </td>
                <td>
                  <button
                    v-if="auth.can('backups:write')"
                    :disabled="busyKey === `toggle-${j.id}`"
                    class="px-2 py-0.5 rounded text-[10px] font-semibold border hover:opacity-80 disabled:opacity-50"
                    :class="j.is_enabled
                      ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                      : 'bg-slate-100 text-slate-500 border-slate-200'"
                    :title="j.is_enabled ? 'Click to pause' : 'Click to activate'"
                    @click="toggleJob(j)"
                  >{{ j.is_enabled ? 'Active' : 'Paused' }}</button>
                  <span
                    v-else
                    class="px-2 py-0.5 rounded text-[10px] font-semibold border"
                    :class="j.is_enabled
                      ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                      : 'bg-slate-100 text-slate-500 border-slate-200'"
                  >{{ j.is_enabled ? 'Active' : 'Paused' }}</span>
                </td>
                <td>
                  <template v-if="j.last_run_at">
                    <div class="text-[11px] text-slate-600">{{ formatDate(j.last_run_at) }}</div>
                    <div
                      class="text-[10px] font-semibold"
                      :class="j.last_status === 'completed' ? 'text-emerald-600' : 'text-rose-600'"
                      :title="j.last_error || ''"
                    >
                      {{ j.last_status === 'completed' ? `Completed · ${formatBytes(j.last_size_bytes)}` : 'Failed' }}
                    </div>
                  </template>
                  <span v-else class="text-[11px] text-slate-400">Never</span>
                </td>
                <td class="text-right whitespace-nowrap">
                  <div class="inline-flex items-center justify-end gap-1">
                    <button
                      v-if="auth.can('backups:write')"
                      class="p-1 rounded text-emerald-600 hover:bg-emerald-50 disabled:opacity-40"
                      title="Run now"
                      :disabled="busyKey === `job-run-${j.id}`"
                      @click="runJobNow(j)"
                    >
                      <Play :class="{ 'animate-pulse': busyKey === `job-run-${j.id}` }" class="w-3.5 h-3.5" />
                    </button>
                    <button
                      v-if="auth.can('backups:write')"
                      class="p-1 rounded text-blue-600 hover:bg-blue-50"
                      title="Edit job"
                      @click="openJobModal(j)"
                    >
                      <Pencil class="w-3.5 h-3.5" />
                    </button>
                    <button
                      v-if="auth.can('backups:write')"
                      class="p-1 rounded text-rose-500 hover:bg-rose-50"
                      title="Delete job"
                      @click="askDeleteJob(j)"
                    >
                      <Trash2 class="w-3.5 h-3.5" />
                    </button>
                  </div>
                </td>
              </tr>
              <tr v-if="!jobs.length">
                <td colspan="7" class="py-10 text-center text-slate-400">
                  No scheduled jobs yet — create one to back up a site, database or mail domain automatically.
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: RUN MANUAL BACKUP ===================== -->
    <div v-if="showRunModal" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-md">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between">
          <div class="font-bold text-slate-900 text-sm flex items-center gap-2">
            <Archive class="w-4 h-4 text-emerald-600" />
            <span>Run backup now</span>
          </div>
          <button @click="showRunModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-5 space-y-3.5">
          <div>
            <label class="block font-semibold text-slate-700 mb-1">What to back up</label>
            <select v-model="runForm.target_type" class="np-input" @change="onRunTypeChange">
              <option value="website">Website files</option>
              <option value="database">Database dump</option>
              <option value="mail">Mail directory</option>
            </select>
          </div>
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Target</label>
            <input
              v-model="runForm.target_identifier"
              :list="`run-${runForm.target_type}-targets`"
              placeholder="Select or type a target"
              class="np-input font-mono"
              @keyup.enter="submitRun"
            />
            <datalist :id="`run-${runForm.target_type}-targets`">
              <option v-for="t in runTargetOptions" :key="t.identifier" :value="t.identifier">{{ t.label }}</option>
            </datalist>
            <p class="text-[10px] text-slate-500 mt-1">{{ runTargetHint }}</p>
          </div>
          <div class="rounded border border-slate-200 bg-slate-50/70 p-2.5 text-[10px] text-slate-500 space-y-1">
            <div class="flex justify-between gap-2">
              <span>Archive format</span>
              <span class="font-mono text-slate-700">tar.gz</span>
            </div>
            <div class="flex justify-between gap-2">
              <span>Stored in</span>
              <span class="font-mono text-slate-700 truncate" :title="overview?.storage?.path">{{ overview?.storage?.path || '/var/backups/nexopanel' }}</span>
            </div>
            <div class="flex justify-between gap-2">
              <span>Integrity</span>
              <span class="text-slate-700">SHA-256 recorded in the manifest</span>
            </div>
          </div>
        </div>
        <div class="px-5 py-3 border-t border-slate-200 flex justify-end gap-2">
          <button @click="showRunModal = false" class="np-btn-secondary" :disabled="runBusy">Cancel</button>
          <button
            @click="submitRun"
            class="np-btn-primary"
            :disabled="runBusy || !runForm.target_identifier.trim()"
          >
            <Loader2 v-if="runBusy" class="w-3.5 h-3.5 animate-spin" />
            <Archive v-else class="w-3.5 h-3.5" />
            {{ runBusy ? 'Backing up...' : 'Start backup' }}
          </button>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: CREATE / EDIT JOB ===================== -->
    <div v-if="showJobModal" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-lg max-h-[92vh] overflow-y-auto">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between">
          <div class="font-bold text-slate-900 text-sm flex items-center gap-2">
            <CalendarClock class="w-4 h-4 text-emerald-600" />
            <span>{{ editingJob ? 'Edit scheduled job' : 'New scheduled job' }}</span>
          </div>
          <button @click="showJobModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-5 space-y-3.5">
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Job name</label>
            <input v-model="jobForm.name" placeholder="Nightly website backup" class="np-input" />
          </div>

          <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label class="block font-semibold text-slate-700 mb-1">What to back up</label>
              <select v-model="jobForm.target_type" class="np-input" @change="onJobTypeChange">
                <option value="website">Website files</option>
                <option value="database">Database dump</option>
                <option value="mail">Mail directory</option>
              </select>
            </div>
            <div>
              <label class="block font-semibold text-slate-700 mb-1">Target</label>
              <input
                v-model="jobForm.target_identifier"
                :list="`job-${jobForm.target_type}-targets`"
                placeholder="Select or type a target"
                class="np-input font-mono"
              />
              <datalist :id="`job-${jobForm.target_type}-targets`">
                <option v-for="t in jobTargetOptions" :key="t.identifier" :value="t.identifier">{{ t.label }}</option>
              </datalist>
            </div>
          </div>
          <p class="text-[10px] text-slate-500 -mt-1">{{ jobTargetHint }}</p>

          <div class="rounded border border-slate-200 p-3 space-y-3">
            <div class="flex items-center justify-between">
              <span class="font-semibold text-slate-700">Schedule</span>
              <span class="text-[10px] text-slate-400">Follows the server timezone</span>
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div>
                <label class="block text-[11px] text-slate-600 mb-1">Repeat</label>
                <select v-model="jobForm.schedule_preset" class="np-input">
                  <option value="daily">Every day</option>
                  <option value="weekly">Every week</option>
                  <option value="monthly">Every month</option>
                  <option value="custom">Custom cron</option>
                </select>
              </div>
              <div v-if="jobForm.schedule_preset !== 'custom'">
                <label class="block text-[11px] text-slate-600 mb-1">Time (HH:MM)</label>
                <input v-model="jobForm.schedule_time" type="time" class="np-input font-mono" />
              </div>
              <div v-if="jobForm.schedule_preset === 'weekly'">
                <label class="block text-[11px] text-slate-600 mb-1">Day of week</label>
                <select v-model="jobForm.week_day" class="np-input">
                  <option value="0">Sunday</option>
                  <option value="1">Monday</option>
                  <option value="2">Tuesday</option>
                  <option value="3">Wednesday</option>
                  <option value="4">Thursday</option>
                  <option value="5">Friday</option>
                  <option value="6">Saturday</option>
                </select>
              </div>
              <div v-if="jobForm.schedule_preset === 'monthly'">
                <label class="block text-[11px] text-slate-600 mb-1">Day of month</label>
                <input v-model.number="jobForm.month_day" type="number" min="1" max="28" class="np-input" />
              </div>
            </div>
            <div v-if="jobForm.schedule_preset === 'custom'">
              <label class="block text-[11px] text-slate-600 mb-1">Cron expression (minute hour day month weekday)</label>
              <input v-model="jobForm.custom_cron" placeholder="0 2 * * *" class="np-input font-mono" />
            </div>
            <div class="flex items-center gap-2 text-[11px] text-slate-600 bg-slate-50 rounded px-2.5 py-1.5">
              <Clock class="w-3.5 h-3.5 text-slate-400 shrink-0" />
              <span>
                {{ describeCron(jobCron) }}
                <span class="font-mono text-slate-400 ml-1">({{ jobCron }})</span>
              </span>
            </div>
          </div>

          <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 items-end">
            <div>
              <label class="block font-semibold text-slate-700 mb-1">Keep copies</label>
              <input v-model.number="jobForm.retention_count" type="number" min="1" max="365" class="np-input" />
              <p class="text-[10px] text-slate-500 mt-1">Older backups of this job are removed after each run.</p>
            </div>
            <label class="flex items-center gap-2.5 px-3 py-2 rounded border border-slate-200 bg-slate-50/60 cursor-pointer">
              <button
                type="button"
                :class="jobForm.is_enabled ? 'bg-emerald-600' : 'bg-slate-300'"
                class="w-8 h-4 rounded-full relative transition-colors shrink-0"
                @click="jobForm.is_enabled = !jobForm.is_enabled"
              >
                <span
                  :class="jobForm.is_enabled ? 'translate-x-4' : 'translate-x-0.5'"
                  class="block w-3 h-3 rounded-full bg-white transition-transform"
                ></span>
              </button>
              <span class="font-semibold text-slate-700">{{ jobForm.is_enabled ? 'Schedule active' : 'Schedule paused' }}</span>
            </label>
          </div>
        </div>
        <div class="px-5 py-3 border-t border-slate-200 flex justify-end gap-2">
          <button @click="showJobModal = false" class="np-btn-secondary" :disabled="jobSaving">Cancel</button>
          <button @click="saveJob" class="np-btn-primary" :disabled="jobSaving">
            <Loader2 v-if="jobSaving" class="w-3.5 h-3.5 animate-spin" />
            <CheckCircle2 v-else class="w-3.5 h-3.5" />
            {{ jobSaving ? 'Saving...' : editingJob ? 'Save changes' : 'Create job' }}
          </button>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: CONFIRM ===================== -->
    <div v-if="confirmState" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-md">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between">
          <div class="font-bold text-slate-900 text-sm flex items-center gap-2">
            <AlertTriangle
              class="w-4 h-4"
              :class="confirmState.tone === 'danger' ? 'text-rose-500' : 'text-amber-500'"
            />
            <span>{{ confirmState.title }}</span>
          </div>
          <button @click="confirmState = null" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-5 text-slate-600 leading-relaxed">
          {{ confirmState.message }}
        </div>
        <div class="px-5 py-3 border-t border-slate-200 flex justify-end gap-2">
          <button @click="confirmState = null" class="np-btn-secondary">Cancel</button>
          <button
            :class="confirmState.tone === 'danger' ? 'np-btn-danger' : 'np-btn-primary'"
            @click="confirmAccept"
          >
            {{ confirmState.confirmLabel }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import {
  AlertTriangle,
  Archive,
  CalendarClock,
  CheckCircle2,
  Clock,
  Database,
  Download,
  Globe,
  HardDrive,
  Loader2,
  Mail,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  Settings,
  ShieldCheck,
  Trash2,
  X,
} from 'lucide-vue-next'
import { useAuthStore } from '~/stores/auth'

type TargetType = 'website' | 'database' | 'mail'
type TabKey = 'overview' | 'history' | 'jobs'

const auth = useAuthStore()
const { apiFetch, apiBase, authHeaders } = useApi()

const activeTab = ref<TabKey>('overview')
const loading = ref(false)
const busyKey = ref('')
const notice = ref('')
const error = ref('')

const overview = ref<any>(null)
const manifests = ref<any[]>([])
const jobs = ref<any[]>([])
const targets = ref<{ websites: any[]; databases: any[]; mail: any[] }>({
  websites: [],
  databases: [],
  mail: [],
})
const verifyMap = ref<Record<number, { valid: boolean; detail: string }>>({})

const tabs = computed(() => [
  { key: 'overview' as const, label: 'Overview', icon: Archive },
  { key: 'history' as const, label: 'Backup History', icon: HardDrive, count: manifests.value.length },
  { key: 'jobs' as const, label: 'Scheduled Jobs', icon: CalendarClock, count: jobs.value.length },
])

function setNotice(message: string) {
  notice.value = message
  error.value = ''
}

function setError(err: any) {
  error.value = err?.message || String(err)
  notice.value = ''
}

/* ---------------------------- formatting ---------------------------- */
function formatBytes(bytes: number) {
  if (!bytes || bytes <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const idx = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)))
  return `${(bytes / Math.pow(1024, idx)).toFixed(idx === 0 ? 0 : 2)} ${units[idx]}`
}

function formatDate(iso: string | null) {
  if (!iso) return '-'
  return iso.replace('T', ' ').slice(0, 19)
}

function typeIcon(type: string) {
  if (type === 'database') return Database
  if (type === 'mail') return Mail
  return Globe
}

function describeCron(expression: string | null) {
  if (!expression) return 'Manual only'
  const parts = expression.trim().split(/\s+/)
  if (parts.length !== 5) return expression
  const [min, hour, dom, mon, dow] = parts
  const time = (h: string, m: string) => {
    const hh = h.padStart(2, '0')
    const mm = m.padStart(2, '0')
    return `${hh}:${mm}`
  }
  if (min === '*' && hour === '*') return 'Every minute'
  if (hour === '*' && /^\d+$/.test(min)) return `Every hour at :${min.padStart(2, '0')}`
  if (dom === '*' && mon === '*' && dow === '*' && /^\d+$/.test(hour) && /^\d+$/.test(min)) {
    return `Every day at ${time(hour, min)}`
  }
  if (dom === '*' && mon === '*' && /^\d$/.test(dow) && /^\d+$/.test(hour) && /^\d+$/.test(min)) {
    const days = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday']
    return `Every ${days[Number(dow)] || `weekday ${dow}`} at ${time(hour, min)}`
  }
  if (mon === '*' && dow === '*' && /^\d+$/.test(dom) && /^\d+$/.test(hour) && /^\d+$/.test(min)) {
    return `Monthly on day ${dom} at ${time(hour, min)}`
  }
  if (min.startsWith('*/') && hour === '*' && dom === '*' && mon === '*' && dow === '*') {
    return `Every ${min.slice(2)} minutes`
  }
  return expression
}

/* ---------------------------- computed ---------------------------- */
const diskPercent = computed(() => {
  const storage = overview.value?.storage
  if (!storage?.total_bytes) return 0
  return Math.round((storage.used_bytes / storage.total_bytes) * 100)
})

const overviewCards = computed(() => {
  const o = overview.value
  const counts = o?.counts || {}
  const storage = o?.storage || {}
  const last = o?.last_backup
  return [
    {
      label: 'Total backups',
      value: String(counts.manifests ?? 0),
      hint: `${counts.completed ?? 0} completed · ${counts.failed ?? 0} failed`,
      icon: Archive,
      tone: 'bg-emerald-50 text-emerald-700 border-emerald-200',
    },
    {
      label: 'Archive size',
      value: formatBytes(o?.total_size_bytes || 0),
      hint: `${formatBytes(storage.backup_bytes || 0)} on disk`,
      icon: HardDrive,
      tone: 'bg-blue-50 text-blue-700 border-blue-200',
    },
    {
      label: 'Disk free',
      value: formatBytes(storage.free_bytes || 0),
      hint: `${diskPercent.value}% of ${formatBytes(storage.total_bytes || 0)} used`,
      icon: HardDrive,
      tone: diskPercent.value > 90
        ? 'bg-rose-50 text-rose-700 border-rose-200'
        : 'bg-amber-50 text-amber-700 border-amber-200',
    },
    {
      label: 'Scheduled jobs',
      value: `${counts.jobs_enabled ?? 0}/${counts.jobs ?? 0}`,
      hint: 'active / total schedules',
      icon: CalendarClock,
      tone: 'bg-violet-50 text-violet-700 border-violet-200',
    },
    {
      label: 'Last backup',
      value: last ? formatDate(last.created_at).slice(5, 16) : 'Never',
      hint: last ? `${last.target_type_label}: ${last.target_identifier}` : 'No backup yet',
      icon: Clock,
      tone: 'bg-sky-50 text-sky-700 border-sky-200',
    },
  ]
})

/* ---------------------------- history filters ---------------------------- */
const historyType = ref('')
const historyStatus = ref('')
const historySearch = ref('')
const historyPage = ref(1)
const historyPageSize = 10

const filteredHistory = computed(() => {
  const q = historySearch.value.trim().toLowerCase()
  return manifests.value.filter((m) => {
    if (historyType.value && m.target_type !== historyType.value) return false
    if (historyStatus.value === 'completed' && m.status !== 'completed') return false
    if (historyStatus.value === 'failed' && m.status === 'completed') return false
    if (q) {
      const haystack = `${m.target_identifier} ${m.job_name || ''} ${m.target_type} ${m.status}`.toLowerCase()
      if (!haystack.includes(q)) return false
    }
    return true
  })
})

const historyTotalPages = computed(() => Math.max(1, Math.ceil(filteredHistory.value.length / historyPageSize)))
const paginatedHistory = computed(() => {
  const start = (historyPage.value - 1) * historyPageSize
  return filteredHistory.value.slice(start, start + historyPageSize)
})

watch([historyType, historyStatus, historySearch], () => {
  historyPage.value = 1
})
watch(historyTotalPages, (total) => {
  if (historyPage.value > total) historyPage.value = total
})

/* ---------------------------- data loading ---------------------------- */
async function load() {
  loading.value = true
  try {
    const [ov, ms, js, tg] = await Promise.all([
      apiFetch<any>('/backups/overview'),
      apiFetch<any[]>('/backups/manifests'),
      apiFetch<any[]>('/backups/jobs'),
      apiFetch<any>('/backups/targets'),
    ])
    overview.value = ov
    manifests.value = ms
    jobs.value = js
    targets.value = tg
  } catch (err) {
    setError(err)
  } finally {
    loading.value = false
  }
}

/* ---------------------------- targets ---------------------------- */
function optionsFor(type: TargetType) {
  if (type === 'website') return targets.value.websites || []
  if (type === 'database') return targets.value.databases || []
  return targets.value.mail || []
}

/* ---------------------------- manual backup ---------------------------- */
const showRunModal = ref(false)
const runBusy = ref(false)
const runForm = reactive<{ target_type: TargetType; target_identifier: string }>({
  target_type: 'website',
  target_identifier: '',
})

const runTargetOptions = computed(() => optionsFor(runForm.target_type))
const runTargetHint = computed(() => {
  if (runForm.target_type === 'website') {
    return 'Archives the website directory under the managed web root into a tar.gz archive.'
  }
  if (runForm.target_type === 'database') {
    return 'Runs a SQL dump of the database and stores it inside the tar.gz archive.'
  }
  return 'Archives the mail domain directory (mailboxes and Maildir folders) into a tar.gz archive.'
})

function onRunTypeChange() {
  const options = optionsFor(runForm.target_type)
  if (!options.some((t: any) => t.identifier === runForm.target_identifier)) {
    runForm.target_identifier = options[0]?.identifier || ''
  }
}

function openRunModal(type?: TargetType, identifier?: string) {
  const targetType = type || 'website'
  runForm.target_type = targetType
  const options = optionsFor(targetType)
  runForm.target_identifier = identifier || options[0]?.identifier || ''
  showRunModal.value = true
}

async function submitRun() {
  const target = runForm.target_identifier.trim()
  if (!target) {
    setError('Choose or enter a backup target first.')
    return
  }
  runBusy.value = true
  try {
    const result = await apiFetch<any>('/backups/run', {
      method: 'POST',
      body: { target_type: runForm.target_type, target_identifier: target },
    })
    showRunModal.value = false
    setNotice(`Backup completed for ${target} (${formatBytes(result.size_bytes)}).`)
    await load()
  } catch (err) {
    setError(err)
    await load()
  } finally {
    runBusy.value = false
  }
}

/* ---------------------------- manifest actions ---------------------------- */
const confirmState = ref<{
  title: string
  message: string
  confirmLabel: string
  tone: 'danger' | 'primary'
  onConfirm: () => Promise<void>
} | null>(null)

async function confirmAccept() {
  const current = confirmState.value
  if (!current) return
  confirmState.value = null
  await current.onConfirm()
}

function askRestore(manifest: any) {
  confirmState.value = {
    title: 'Restore backup',
    message: `Restore ${manifest.target_type_label.toLowerCase()} "${manifest.target_identifier}" from ${formatDate(manifest.created_at)}? The current files or database content will be overwritten.`,
    confirmLabel: 'Restore now',
    tone: 'danger',
    onConfirm: async () => {
      busyKey.value = `restore-${manifest.id}`
      try {
        const result = await apiFetch<any>(`/backups/manifests/${manifest.id}/restore`, {
          method: 'POST',
        })
        setNotice(result.detail || `Backup ${manifest.target_identifier} restored.`)
        await load()
      } catch (err) {
        setError(err)
      } finally {
        busyKey.value = ''
      }
    },
  }
}

function askDeleteManifest(manifest: any) {
  confirmState.value = {
    title: 'Delete backup',
    message: `Delete the backup of ${manifest.target_type_label.toLowerCase()} "${manifest.target_identifier}" from ${formatDate(manifest.created_at)}? The archive on disk is removed as well. This cannot be undone.`,
    confirmLabel: 'Delete backup',
    tone: 'danger',
    onConfirm: async () => {
      busyKey.value = `delete-${manifest.id}`
      try {
        await apiFetch(`/backups/manifests/${manifest.id}`, { method: 'DELETE' })
        delete verifyMap.value[manifest.id]
        setNotice(`Backup of ${manifest.target_identifier} deleted.`)
        await load()
      } catch (err) {
        setError(err)
      } finally {
        busyKey.value = ''
      }
    },
  }
}

async function verifyManifest(manifest: any) {
  busyKey.value = `verify-${manifest.id}`
  try {
    const result = await apiFetch<any>(`/backups/manifests/${manifest.id}/verify`, {
      method: 'POST',
    })
    verifyMap.value = {
      ...verifyMap.value,
      [manifest.id]: { valid: result.valid, detail: result.detail },
    }
    if (result.valid) {
      setNotice(`Integrity check passed for ${manifest.target_identifier}: ${result.detail}`)
    } else {
      setError(`Integrity check failed for ${manifest.target_identifier}: ${result.detail}`)
    }
  } catch (err) {
    setError(err)
  } finally {
    busyKey.value = ''
  }
}

async function downloadBackup(manifest: any) {
  try {
    const response = await fetch(`${apiBase}/backups/manifests/${manifest.id}/download`, {
      headers: authHeaders(),
    })
    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      throw new Error(data.detail || `Download failed (${response.status})`)
    }
    const blob = await response.blob()
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = manifest.filename || `backup-${manifest.id}.tar.gz`
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(url)
  } catch (err) {
    setError(err)
  }
}

/* ---------------------------- retention prune ---------------------------- */
const pruning = ref(false)

function askPrune() {
  const expired = overview.value?.retention?.expired_count || 0
  const size = formatBytes(overview.value?.retention?.expired_size_bytes || 0)
  if (!expired) {
    setNotice('No backups are older than the retention window.')
    return
  }
  confirmState.value = {
    title: 'Apply retention policy',
    message: `${expired} backup${expired === 1 ? '' : 's'} (${size}) are older than ${overview.value?.retention?.days ?? 14} days. Delete them and their archives now?`,
    confirmLabel: 'Prune expired backups',
    tone: 'danger',
    onConfirm: async () => {
      pruning.value = true
      try {
        const result = await apiFetch<any>('/backups/prune', { method: 'POST' })
        setNotice(
          `Retention applied: removed ${result.removed_manifests} manifest(s) and ${result.removed_files} archive(s), freeing ${formatBytes(result.freed_bytes)}.`
        )
        await load()
      } catch (err) {
        setError(err)
      } finally {
        pruning.value = false
      }
    },
  }
}

/* ---------------------------- scheduled jobs ---------------------------- */
const showJobModal = ref(false)
const jobSaving = ref(false)
const editingJob = ref<any>(null)
const jobForm = reactive({
  name: '',
  target_type: 'website' as TargetType,
  target_identifier: '',
  schedule_preset: 'daily' as 'hourly' | 'daily' | 'weekly' | 'monthly' | 'custom',
  schedule_time: '02:00',
  week_day: '0',
  month_day: 1,
  custom_cron: '0 2 * * *',
  retention_count: 7,
  is_enabled: true,
})

const jobTargetOptions = computed(() => optionsFor(jobForm.target_type))
const jobTargetHint = computed(() => {
  if (jobForm.target_type === 'website') return 'Directory under the managed web root (for example a site name).'
  if (jobForm.target_type === 'database') return 'Name of a managed MariaDB/PostgreSQL database.'
  return 'Mail domain directory (for example example.com).'
})

function splitTime(time: string) {
  const [h, m] = (time || '02:00').split(':').map((v) => Number(v))
  return { hour: Number.isFinite(h) ? h : 2, minute: Number.isFinite(m) ? m : 0 }
}

function timeString(hour: number, minute: number) {
  return `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`
}

const jobCron = computed(() => {
  if (jobForm.schedule_preset === 'custom') return (jobForm.custom_cron || '').trim()
  const { hour, minute } = splitTime(jobForm.schedule_time)
  if (jobForm.schedule_preset === 'daily') return `${minute} ${hour} * * *`
  if (jobForm.schedule_preset === 'weekly') return `${minute} ${hour} * * ${jobForm.week_day}`
  if (jobForm.schedule_preset === 'monthly') {
    const day = Math.min(28, Math.max(1, Number(jobForm.month_day) || 1))
    return `${minute} ${hour} ${day} * *`
  }
  return `${minute} * * * *`
})

function onJobTypeChange() {
  const options = optionsFor(jobForm.target_type)
  if (!options.some((t: any) => t.identifier === jobForm.target_identifier)) {
    jobForm.target_identifier = options[0]?.identifier || ''
  }
}

function openJobModal(job?: any) {
  editingJob.value = job || null
  if (job) {
    jobForm.name = job.name
    jobForm.target_type = job.target_type
    jobForm.target_identifier = job.target_identifier
    jobForm.retention_count = job.retention_count
    jobForm.is_enabled = job.is_enabled
    const expr = (job.cron_expression || '').trim()
    const daily = expr.match(/^(\d+)\s+(\d+)\s+\*\s+\*\s+\*$/)
    const weekly = expr.match(/^(\d+)\s+(\d+)\s+\*\s+\*\s+(\d)$/)
    const monthly = expr.match(/^(\d+)\s+(\d+)\s+(\d+)\s+\*\s+\*$/)
    if (daily) {
      jobForm.schedule_preset = 'daily'
      jobForm.schedule_time = timeString(Number(daily[2]), Number(daily[1]))
    } else if (weekly) {
      jobForm.schedule_preset = 'weekly'
      jobForm.schedule_time = timeString(Number(weekly[2]), Number(weekly[1]))
      jobForm.week_day = weekly[3]
    } else if (monthly) {
      jobForm.schedule_preset = 'monthly'
      jobForm.schedule_time = timeString(Number(monthly[2]), Number(monthly[1]))
      jobForm.month_day = Number(monthly[3]) || 1
    } else {
      jobForm.schedule_preset = 'custom'
      jobForm.custom_cron = expr || '0 2 * * *'
    }
  } else {
    const options = optionsFor('website')
    jobForm.name = ''
    jobForm.target_type = 'website'
    jobForm.target_identifier = options[0]?.identifier || ''
    jobForm.schedule_preset = 'daily'
    jobForm.schedule_time = '02:00'
    jobForm.week_day = '0'
    jobForm.month_day = 1
    jobForm.custom_cron = '0 2 * * *'
    jobForm.retention_count = 7
    jobForm.is_enabled = true
  }
  showJobModal.value = true
}

async function saveJob() {
  const name = jobForm.name.trim()
  const identifier = jobForm.target_identifier.trim()
  if (name.length < 2) {
    setError('The job name must be at least 2 characters long.')
    return
  }
  if (!identifier) {
    setError('Choose or enter a target for the job.')
    return
  }
  if (!jobCron.value || jobCron.value.trim().split(/\s+/).length !== 5) {
    setError('Enter a valid 5-field cron expression (for example 0 2 * * *).')
    return
  }
  jobSaving.value = true
  try {
    const body = {
      name,
      target_type: jobForm.target_type,
      target_identifier: identifier,
      cron_expression: jobCron.value,
      retention_count: Math.max(1, Math.min(365, Number(jobForm.retention_count) || 7)),
      is_enabled: jobForm.is_enabled,
    }
    if (editingJob.value) {
      await apiFetch(`/backups/jobs/${editingJob.value.id}`, { method: 'PUT', body })
      setNotice(`Scheduled job "${name}" updated.`)
    } else {
      await apiFetch('/backups/jobs', { method: 'POST', body })
      setNotice(`Scheduled job "${name}" created.`)
    }
    showJobModal.value = false
    await load()
  } catch (err) {
    setError(err)
  } finally {
    jobSaving.value = false
  }
}

async function toggleJob(job: any) {
  busyKey.value = `toggle-${job.id}`
  try {
    await apiFetch(`/backups/jobs/${job.id}`, {
      method: 'PUT',
      body: { is_enabled: !job.is_enabled },
    })
    setNotice(`Scheduled job "${job.name}" ${job.is_enabled ? 'paused' : 'activated'}.`)
    await load()
  } catch (err) {
    setError(err)
  } finally {
    busyKey.value = ''
  }
}

async function runJobNow(job: any) {
  busyKey.value = `job-run-${job.id}`
  try {
    const result = await apiFetch<any>(`/backups/jobs/${job.id}/run`, { method: 'POST' })
    if (result.status === 'completed') {
      setNotice(
        `Job "${job.name}" completed: ${job.target_identifier} (${formatBytes(result.size_bytes)}).`
      )
    } else {
      setError(`Job "${job.name}" failed: ${result.error_message || 'unknown error'}`)
    }
    await load()
  } catch (err) {
    setError(err)
  } finally {
    busyKey.value = ''
  }
}

function askDeleteJob(job: any) {
  confirmState.value = {
    title: 'Delete scheduled job',
    message: `Delete the schedule "${job.name}"? Existing backup archives and their history entries are kept; only the automatic schedule is removed.`,
    confirmLabel: 'Delete job',
    tone: 'danger',
    onConfirm: async () => {
      busyKey.value = `delete-job-${job.id}`
      try {
        await apiFetch(`/backups/jobs/${job.id}`, { method: 'DELETE' })
        setNotice(`Scheduled job "${job.name}" deleted.`)
        await load()
      } catch (err) {
        setError(err)
      } finally {
        busyKey.value = ''
      }
    },
  }
}

onMounted(load)
</script>
