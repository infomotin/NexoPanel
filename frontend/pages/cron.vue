<template>
  <div class="space-y-4">
    <!-- ===================== Header ===================== -->
    <div class="flex items-start justify-between gap-4">
      <div>
        <h1 class="text-base font-bold text-slate-900">Cron Job</h1>
        <p class="text-xs text-slate-500 mt-0.5">
          Task scheduling and script library for this server.
        </p>
      </div>
      <div class="flex items-center gap-2">
        <span class="px-1.5 py-0.5 rounded bg-amber-100 text-amber-700 text-[9px] font-bold">FREE</span>
        <span class="px-1.5 py-0.5 rounded bg-slate-800 text-white text-[9px] font-bold">PRO</span>
        <button class="np-btn-secondary" @click="exportTasks">
          <Download class="w-3.5 h-3.5" /> Export
        </button>
        <button class="np-btn-secondary" @click="pickImportFile">
          <Upload class="w-3.5 h-3.5" /> Import
        </button>
        <input ref="importInput" type="file" accept="application/json,.json" class="hidden" @change="importTasks" />
      </div>
    </div>

    <!-- ===================== Tabs ===================== -->
    <div class="flex items-center gap-1 border-b border-slate-200">
      <button
        v-for="tab in tabs"
        :key="tab.key"
        @click="activeTab = tab.key"
        :class="activeTab === tab.key
          ? 'border-emerald-600 text-emerald-700 bg-emerald-50/50'
          : 'border-transparent text-slate-500 hover:text-slate-800'"
        class="px-3 py-2 text-xs font-medium border-b-2 -mb-px transition-colors flex items-center gap-1.5"
      >
        <component :is="tab.icon" class="w-3.5 h-3.5" />
        {{ tab.label }}
        <span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 text-[10px]">{{ tab.count }}</span>
      </button>
    </div>

    <div v-if="error" class="px-3 py-2 rounded bg-rose-50 border border-rose-200 text-rose-700 text-xs flex items-start gap-2">
      <AlertTriangle class="w-4 h-4 shrink-0 mt-px" />
      <span class="flex-1">{{ error }}</span>
      <button @click="error = ''" class="text-rose-500 hover:text-rose-700"><X class="w-3.5 h-3.5" /></button>
    </div>
    <div v-if="notice" class="px-3 py-2 rounded bg-emerald-50 border border-emerald-200 text-emerald-700 text-xs flex items-start gap-2">
      <CheckCircle2 class="w-4 h-4 shrink-0 mt-px" />
      <span class="flex-1">{{ notice }}</span>
      <button @click="notice = ''" class="text-emerald-600 hover:text-emerald-800"><X class="w-3.5 h-3.5" /></button>
    </div>

    <!-- ===================== Task list ===================== -->
    <div v-if="activeTab === 'tasks'">
      <div class="np-card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 bg-slate-50/60">
          <div class="flex items-center gap-2">
            <h2 class="text-xs font-bold text-slate-800">Task Scheduling</h2>
            <span class="text-[10px] text-slate-500">
              {{ jobs.length }} task{{ jobs.length === 1 ? '' : 's' }} ·
              {{ meta.counts?.enabled ?? 0 }} active
            </span>
          </div>
          <div class="flex items-center gap-2">
            <select v-model="categoryFilter" class="np-input w-40 !py-1">
              <option value="">All categories</option>
              <option v-for="c in categories" :key="c" :value="c">{{ c }}</option>
            </select>
            <div class="relative">
              <Search class="w-3.5 h-3.5 absolute left-2 top-1/2 -translate-y-1/2 text-slate-400" />
              <input
                v-model="search"
                @keyup.enter="loadJobs"
                placeholder="Task name or fuzzy search"
                class="np-input w-56 !py-1 pl-7"
              />
            </div>
            <button class="np-btn-primary" @click="openTaskModal('create')">
              <Plus class="w-3.5 h-3.5" /> Add Task
            </button>
          </div>
        </div>

        <div class="overflow-x-auto">
          <table class="np-table">
            <thead>
              <tr>
                <th>Name</th>
                <th>Status</th>
                <th>Execute cycle</th>
                <th class="text-center">Number of Save</th>
                <th>Backup to</th>
                <th>Last execute time</th>
                <th class="text-right">Operate</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="j in jobs" :key="j.id" class="hover:bg-slate-50/70">
                <td class="font-semibold text-slate-800">
                  {{ j.name }}
                  <div class="text-[10px] font-normal text-slate-400 mt-0.5">
                    {{ j.job_type }} · {{ j.execute_user }}
                    <span v-if="j.remark"> · {{ j.remark }}</span>
                  </div>
                </td>
                <td>
                  <button
                    @click="toggleJob(j)"
                    :class="j.is_enabled
                      ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                      : 'bg-slate-100 text-slate-500 border-slate-200'"
                    class="px-2 py-0.5 rounded text-[11px] border hover:opacity-80"
                  >
                    {{ j.is_enabled ? 'Running' : 'Paused' }}
                  </button>
                </td>
                <td class="text-[11px]">{{ j.schedule_description }}</td>
                <td class="text-[11px] text-center tabular-nums">{{ j.run_count }}</td>
                <td class="text-[11px]">{{ j.backup_to || '--' }}</td>
                <td class="text-[11px]">
                  <template v-if="j.last_run_at">
                    {{ new Date(j.last_run_at).toLocaleString() }}
                    <span
                      :class="j.last_status === 'success' ? 'text-emerald-600' : 'text-rose-600'"
                      class="ml-1"
                    >{{ j.last_status }}</span>
                  </template>
                  <span v-else class="text-slate-400">Never</span>
                </td>
                <td class="text-right whitespace-nowrap space-x-2">
                  <button @click="runJob(j)" class="text-emerald-600 hover:underline">Execute</button>
                  <button @click="openTaskModal('edit', j)" class="text-blue-600 hover:underline">Edit</button>
                  <button @click="openLogModal('job', j)" class="text-slate-600 hover:underline">Log</button>
                  <button @click="confirmDelete('job', j)" class="text-rose-600 hover:underline">Delete</button>
                </td>
              </tr>
              <tr v-if="!jobs.length">
                <td colspan="7" class="text-center text-slate-400 py-8 text-xs">
                  No scheduled tasks yet — use <span class="font-semibold">Add Task</span> to create one.
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ===================== Script library ===================== -->
    <div v-else>
      <div class="np-card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 bg-slate-50/60">
          <div class="flex items-center gap-2">
            <h2 class="text-xs font-bold text-slate-800">Script library</h2>
            <span class="text-[10px] text-slate-500">{{ scripts.length }} script{{ scripts.length === 1 ? '' : 's' }}</span>
          </div>
          <div class="flex items-center gap-2">
            <div class="relative">
              <Search class="w-3.5 h-3.5 absolute left-2 top-1/2 -translate-y-1/2 text-slate-400" />
              <input v-model="scriptSearch" placeholder="Please enter keywords" class="np-input w-56 !py-1 pl-7" />
            </div>
            <button class="np-btn-primary" @click="openScriptModal('create')">
              <Plus class="w-3.5 h-3.5" /> Create Script
            </button>
          </div>
        </div>

        <div class="overflow-x-auto">
          <table class="np-table">
            <thead>
              <tr>
                <th>Name</th>
                <th>Type</th>
                <th>Return type</th>
                <th>Remark</th>
                <th>Create time</th>
                <th>Last execute time</th>
                <th class="text-right">Operate</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in filteredScripts" :key="s.id" class="hover:bg-slate-50/70">
                <td class="font-semibold text-slate-800">
                  {{ s.name }}
                  <span v-if="s.is_builtin" class="ml-1 px-1 py-0.5 rounded bg-slate-100 text-slate-500 text-[9px] font-normal">built-in</span>
                </td>
                <td class="uppercase text-[11px]">{{ s.script_type }}</td>
                <td class="text-[11px]">{{ s.return_type }}</td>
                <td class="text-[11px] text-slate-600 max-w-xs truncate">{{ s.remark || '--' }}</td>
                <td class="text-[11px]">{{ s.created_at ? new Date(s.created_at).toLocaleString() : '--' }}</td>
                <td class="text-[11px]">
                  <template v-if="s.last_run_at">
                    {{ new Date(s.last_run_at).toLocaleString() }}
                    <span :class="s.last_status === 'success' ? 'text-emerald-600' : 'text-rose-600'" class="ml-1">{{ s.last_status }}</span>
                  </template>
                  <span v-else class="text-slate-400">Never</span>
                </td>
                <td class="text-right whitespace-nowrap space-x-2">
                  <button @click="runScript(s)" class="text-emerald-600 hover:underline">Execute</button>
                  <button @click="openScriptModal('edit', s)" class="text-blue-600 hover:underline">Edit</button>
                  <button @click="openLogModal('script', s)" class="text-slate-600 hover:underline">Log</button>
                  <button @click="confirmDelete('script', s)" class="text-rose-600 hover:underline">Delete</button>
                </td>
              </tr>
              <tr v-if="!filteredScripts.length">
                <td colspan="7" class="text-center text-slate-400 py-8 text-xs">No scripts found.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ===================== Task modal ===================== -->
    <div v-if="taskModal.open" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg w-full max-w-2xl max-h-[90vh] overflow-y-auto shadow-xl">
        <div class="flex items-center justify-between px-5 py-3 border-b border-slate-200 sticky top-0 bg-white rounded-t-lg">
          <h3 class="text-sm font-bold text-slate-900">{{ taskModal.mode === 'create' ? 'Add Task' : 'Edit Task' }}</h3>
          <button @click="taskModal.open = false" class="text-slate-400 hover:text-slate-700"><X class="w-4 h-4" /></button>
        </div>

        <div class="p-5 space-y-4">
          <!-- Task type -->
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <label class="block">
              <span class="text-[11px] font-medium text-slate-600">Task type</span>
              <select v-model="form.job_type" class="np-input mt-1">
                <option value="shell">Shell Script</option>
                <option value="url">URL Webhook</option>
                <option value="backup_site">Backup Website</option>
                <option value="backup_db">Backup Database</option>
                <option value="log_rotate">Rotate Nginx Logs</option>
              </select>
            </label>
            <label class="block">
              <span class="text-[11px] font-medium text-slate-600">Task name</span>
              <input v-model="form.name" placeholder="Please enter task name" class="np-input mt-1" />
            </label>
          </div>

          <!-- Execute cycle -->
          <div class="border border-slate-200 rounded-lg p-3 space-y-3 bg-slate-50/40">
            <span class="text-[11px] font-medium text-slate-600">Execute cycle</span>
            <div class="flex flex-wrap items-center gap-2">
              <select v-model="form.schedule_type" class="np-input w-36 !py-1">
                <option value="minute">Minute</option>
                <option value="hour">Hour</option>
                <option value="day">Daily</option>
                <option value="week">Weekly</option>
                <option value="month">Monthly</option>
                <option value="custom">Custom</option>
              </select>

              <template v-if="form.schedule_type === 'custom'">
                <input
                  v-model="form.custom_schedule"
                  placeholder="0 2 * * *"
                  class="np-input w-40 !py-1 font-mono"
                />
                <span class="text-[11px] text-slate-500">Five-field cron expression.</span>
              </template>
              <template v-else-if="form.schedule_type === 'hour' || form.schedule_type === 'day' || form.schedule_type === 'week' || form.schedule_type === 'month'">
                <select v-if="form.schedule_type !== 'hour'" v-model.number="scheduleHour" class="np-input w-24 !py-1">
                  <option v-for="h in hours" :key="h" :value="h">{{ String(h).padStart(2, '0') }} Hours</option>
                </select>
                <select v-model.number="scheduleMinute" class="np-input w-24 !py-1">
                  <option v-for="m in minutes" :key="m" :value="m">{{ String(m).padStart(2, '0') }} Minutes</option>
                </select>
              </template>
              <span v-else class="text-[11px] text-slate-500">Execute once every minute.</span>
            </div>

            <!-- Weekdays -->
            <div v-if="form.schedule_type === 'week'" class="flex flex-wrap gap-1.5">
              <button
                v-for="d in weekdays"
                :key="d.value"
                @click="toggleWeekDay(d.value)"
                :class="form.week_days.includes(d.value)
                  ? 'bg-emerald-600 text-white border-emerald-600'
                  : 'bg-white text-slate-600 border-slate-300'"
                class="px-2 py-1 rounded text-[11px] border"
              >{{ d.label }}</button>
            </div>

            <!-- Month days -->
            <div v-if="form.schedule_type === 'month'" class="flex items-center gap-2">
              <input v-model="form.month_days" placeholder="1,15" class="np-input w-32 !py-1 font-mono" />
              <span class="text-[11px] text-slate-500">Day(s) of the month, separated by commas (1-31).</span>
            </div>

            <div class="text-[11px] text-slate-500">
              Runs as <span class="font-mono text-slate-700">{{ previewSchedule }}</span> ·
              <span class="font-medium text-slate-700">{{ previewDescription }}</span>
            </div>
          </div>

          <!-- Execute user / options -->
          <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <label class="block">
              <span class="text-[11px] font-medium text-slate-600">Execute user</span>
              <select v-model="form.execute_user" class="np-input mt-1">
                <option value="root">root</option>
                <option value="www-data">www-data</option>
                <option value="nexopanel">nexopanel</option>
              </select>
            </label>
            <label class="block">
              <span class="text-[11px] font-medium text-slate-600">Category</span>
              <input v-model="form.category" placeholder="system" class="np-input mt-1" />
            </label>
            <label class="block">
              <span class="text-[11px] font-medium text-slate-600">Backup to</span>
              <input v-model="form.backup_to" placeholder="Local Disk" class="np-input mt-1" />
            </label>
          </div>

          <label class="flex items-center gap-2 text-xs text-slate-700">
            <input v-model="form.multiple_executions" type="checkbox" class="rounded border-slate-300" />
            Multiple executions — allow this task to overlap with a previous run
          </label>

          <label class="block">
            <span class="text-[11px] font-medium text-slate-600">Remark</span>
            <input v-model="form.remark" placeholder="Please enter remark" class="np-input mt-1" />
          </label>

          <!-- Script body -->
          <template v-if="form.job_type === 'shell'">
            <div class="space-y-1.5">
              <div class="flex items-center justify-between">
                <span class="text-[11px] font-medium text-slate-600">Script content</span>
                <div class="flex items-center gap-2">
                  <select v-model="form.script_type" class="np-input w-24 !py-1">
                    <option value="bash">bash</option>
                    <option value="python">python</option>
                  </select>
                  <button class="np-btn-secondary !py-1" @click="scriptPicker.open = true">
                    <FileText class="w-3.5 h-3.5" /> Select script
                  </button>
                </div>
              </div>
              <textarea
                v-model="form.script_content"
                rows="10"
                spellcheck="false"
                placeholder="Please enter script content"
                class="np-input font-mono !text-[11px] leading-relaxed"
              ></textarea>
              <div
                v-if="dangerousFindings.length"
                class="px-2.5 py-2 rounded bg-rose-50 border border-rose-200 text-rose-700 text-[11px]"
              >
                <div class="flex items-center gap-1.5 font-semibold">
                  <AlertTriangle class="w-3.5 h-3.5" />
                  These commands are not allowed: {{ dangerousFindings.join(', ') }}
                </div>
              </div>
              <p class="text-[11px] text-amber-700 bg-amber-50 border border-amber-200 rounded px-2.5 py-2 leading-relaxed">
                {{ dangerousNotice }}
              </p>
            </div>
          </template>

          <!-- Target for non-shell task types -->
          <label v-else class="block">
            <span class="text-[11px] font-medium text-slate-600">
              {{ form.job_type === 'url' ? 'Target URL' : form.job_type === 'log_rotate' ? 'Service' : 'Backup target' }}
            </span>
            <input
              v-model="form.command_or_target"
              :placeholder="form.job_type === 'url' ? 'https://example.com/cron' : 'domain.com'"
              class="np-input mt-1 font-mono"
            />
          </label>
        </div>

        <div class="flex justify-end gap-2 px-5 py-3 border-t border-slate-200 bg-slate-50/60 rounded-b-lg">
          <button class="np-btn-secondary" @click="taskModal.open = false">Cancel</button>
          <button class="np-btn-primary" :disabled="busy" @click="saveTask">
            <Loader2 v-if="busy" class="w-3.5 h-3.5 animate-spin" />
            Confirm
          </button>
        </div>
      </div>
    </div>

    <!-- ===================== Script library modal ===================== -->
    <div v-if="scriptModal.open" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg w-full max-w-xl shadow-xl">
        <div class="flex items-center justify-between px-5 py-3 border-b border-slate-200">
          <h3 class="text-sm font-bold text-slate-900">
            {{ scriptModal.mode === 'create' ? 'Create Script' : 'Edit Script' }}
          </h3>
          <button @click="scriptModal.open = false" class="text-slate-400 hover:text-slate-700"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-5 space-y-3">
          <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <label class="block">
              <span class="text-[11px] font-medium text-slate-600">Name</span>
              <input v-model="scriptForm.name" placeholder="Please enter name" class="np-input mt-1" />
            </label>
            <label class="block">
              <span class="text-[11px] font-medium text-slate-600">Type</span>
              <select v-model="scriptForm.script_type" class="np-input mt-1">
                <option value="bash">bash</option>
                <option value="python">python</option>
              </select>
            </label>
            <label class="block">
              <span class="text-[11px] font-medium text-slate-600">Return type</span>
              <select v-model="scriptForm.return_type" class="np-input mt-1">
                <option value="string">string</option>
                <option value="float">float</option>
              </select>
            </label>
          </div>
          <label class="block">
            <span class="text-[11px] font-medium text-slate-600">Remark</span>
            <input v-model="scriptForm.remark" placeholder="Please enter remark" class="np-input mt-1" />
          </label>
          <label class="block">
            <span class="text-[11px] font-medium text-slate-600">Script content</span>
            <textarea
              v-model="scriptForm.content"
              rows="12"
              spellcheck="false"
              placeholder="Please enter script content"
              class="np-input mt-1 font-mono !text-[11px] leading-relaxed"
            ></textarea>
          </label>
        </div>
        <div class="flex justify-end gap-2 px-5 py-3 border-t border-slate-200 bg-slate-50/60 rounded-b-lg">
          <button class="np-btn-secondary" @click="scriptModal.open = false">Cancel</button>
          <button class="np-btn-primary" :disabled="busy" @click="saveScript">Confirm</button>
        </div>
      </div>
    </div>

    <!-- ===================== Script picker ===================== -->
    <div v-if="scriptPicker.open" class="fixed inset-0 bg-black/40 flex items-center justify-center z-[60] p-4">
      <div class="bg-white rounded-lg w-full max-w-lg shadow-xl">
        <div class="flex items-center justify-between px-5 py-3 border-b border-slate-200">
          <h3 class="text-sm font-bold text-slate-900">Select script</h3>
          <button @click="scriptPicker.open = false" class="text-slate-400 hover:text-slate-700"><X class="w-4 h-4" /></button>
        </div>
        <div class="max-h-80 overflow-y-auto">
          <button
            v-for="s in scripts"
            :key="s.id"
            @click="chooseScript(s)"
            class="w-full text-left px-5 py-2.5 border-b border-slate-100 hover:bg-emerald-50/50 flex items-center justify-between gap-3"
          >
            <div class="min-w-0">
              <p class="text-xs font-semibold text-slate-800 truncate">{{ s.name }}</p>
              <p class="text-[10px] text-slate-500 truncate">{{ s.remark || s.script_type }}</p>
            </div>
            <span class="text-[10px] uppercase text-slate-400 shrink-0">{{ s.script_type }}</span>
          </button>
          <p v-if="!scripts.length" class="px-5 py-6 text-center text-xs text-slate-400">The script library is empty.</p>
        </div>
        <div class="flex justify-end px-5 py-3 border-t border-slate-200 bg-slate-50/60 rounded-b-lg">
          <button class="np-btn-secondary" @click="scriptPicker.open = false">Cancel</button>
        </div>
      </div>
    </div>

    <!-- ===================== Log modal ===================== -->
    <div v-if="logModal.open" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg w-full max-w-3xl max-h-[85vh] flex flex-col shadow-xl">
        <div class="flex items-center justify-between px-5 py-3 border-b border-slate-200">
          <h3 class="text-sm font-bold text-slate-900">Execution log — {{ logModal.title }}</h3>
          <button @click="logModal.open = false" class="text-slate-400 hover:text-slate-700"><X class="w-4 h-4" /></button>
        </div>
        <div class="flex-1 overflow-y-auto p-4 space-y-2">
          <div v-for="entry in logModal.entries" :key="entry.id" class="border border-slate-200 rounded-lg overflow-hidden">
            <div class="flex items-center justify-between gap-2 px-3 py-2 bg-slate-50 border-b border-slate-200">
              <div class="flex items-center gap-2 min-w-0">
                <span
                  :class="entry.status === 'success'
                    ? 'bg-emerald-50 text-emerald-700'
                    : 'bg-rose-50 text-rose-700'"
                  class="px-1.5 py-0.5 rounded text-[10px] font-semibold"
                >{{ entry.status }}</span>
                <span class="text-[10px] text-slate-500 truncate">
                  {{ entry.trigger }} · {{ entry.execute_user }}
                </span>
              </div>
              <span class="text-[10px] text-slate-400 shrink-0">
                {{ entry.finished_at ? new Date(entry.finished_at).toLocaleString() : '' }}
              </span>
            </div>
            <pre class="px-3 py-2 text-[11px] font-mono text-slate-700 whitespace-pre-wrap break-all max-h-56 overflow-y-auto">{{ entry.output || '(no output)' }}</pre>
          </div>
          <p v-if="!logModal.entries.length" class="text-center text-xs text-slate-400 py-8">No execution has been recorded yet.</p>
        </div>
        <div class="flex justify-end px-5 py-3 border-t border-slate-200 bg-slate-50/60 rounded-b-lg">
          <button class="np-btn-secondary" @click="logModal.open = false">Close</button>
        </div>
      </div>
    </div>

    <!-- ===================== Delete confirmation ===================== -->
    <div v-if="deleteTarget" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg w-full max-w-sm p-5 space-y-3 shadow-xl">
        <h3 class="text-sm font-bold text-slate-900">Delete {{ deleteTarget.kind === 'job' ? 'task' : 'script' }}</h3>
        <p class="text-xs text-slate-600">
          Are you sure you want to delete <span class="font-semibold">{{ deleteTarget.item.name }}</span>? This cannot be undone.
        </p>
        <div class="flex justify-end gap-2">
          <button class="np-btn-secondary" @click="deleteTarget = null">Cancel</button>
          <button class="np-btn-danger" :disabled="busy" @click="performDelete">Delete</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  FileText,
  Loader2,
  Plus,
  Search,
  Upload,
  X,
  Clock,
  Library,
} from 'lucide-vue-next'

const { apiFetch } = useApi()

type TabKey = 'tasks' | 'scripts'

const activeTab = ref<TabKey>('tasks')
const busy = ref(false)
const error = ref('')
const notice = ref('')

const jobs = ref<any[]>([])
const scripts = ref<any[]>([])
const meta = ref<any>({ counts: { total: 0, enabled: 0, disabled: 0 }, categories: [] })
const search = ref('')
const categoryFilter = ref('')
const scriptSearch = ref('')

const taskModal = reactive({ open: false, mode: 'create' as 'create' | 'edit', id: null as number | null })
const scriptModal = reactive({ open: false, mode: 'create' as 'create' | 'edit', id: null as number | null })
const scriptPicker = reactive({ open: false })
const logModal = reactive({ open: false, title: '', entries: [] as any[] })
const deleteTarget = ref<any>(null)
const importInput = ref<HTMLInputElement | null>(null)

const tabs = computed(() => [
  { key: 'tasks' as TabKey, label: 'Cron Job', icon: Clock, count: jobs.value.length },
  { key: 'scripts' as TabKey, label: 'Script library', icon: Library, count: scripts.value.length },
])

const categories = computed(() => {
  const fromMeta: string[] = meta.value?.categories || []
  const fromJobs: string[] = jobs.value.map((j: any) => j.category).filter(Boolean)
  return Array.from(new Set([...fromMeta, ...fromJobs])).sort()
})

const filteredScripts = computed(() => {
  const term = scriptSearch.value.trim().toLowerCase()
  if (!term) return scripts.value
  return scripts.value.filter((s: any) =>
    [s.name, s.remark, s.script_type].some((v: string) => (v || '').toLowerCase().includes(term)),
  )
})

// ---------------------------------------------------------------------------
// Task form
// ---------------------------------------------------------------------------
const form = reactive({
  name: '',
  job_type: 'shell',
  schedule_type: 'day',
  schedule_time: '01:30',
  week_days: [] as number[],
  month_days: '1',
  custom_schedule: '0 1 * * *',
  execute_user: 'root',
  script_type: 'bash',
  script_content: '',
  script_id: null as number | null,
  multiple_executions: false,
  backup_to: '',
  category: 'system',
  remark: '',
  is_enabled: true,
  command_or_target: '',
})

const scriptForm = reactive({
  name: '',
  script_type: 'bash',
  return_type: 'string',
  remark: '',
  content: '',
})

const hours = Array.from({ length: 24 }, (_, i) => i)
const minutes = Array.from({ length: 60 }, (_, i) => i)
const weekdays = [
  { value: 1, label: 'Monday' },
  { value: 2, label: 'Tuesday' },
  { value: 3, label: 'Wednesday' },
  { value: 4, label: 'Thursday' },
  { value: 5, label: 'Friday' },
  { value: 6, label: 'Saturday' },
  { value: 0, label: 'Sunday' },
]

const scheduleHour = computed({
  get: () => Number(form.schedule_time.split(':')[0] || 0),
  set: (value: number) => {
    form.schedule_time = `${String(value).padStart(2, '0')}:${String(scheduleMinute.value).padStart(2, '0')}`
  },
})
const scheduleMinute = computed({
  get: () => Number(form.schedule_time.split(':')[1] || 0),
  set: (value: number) => {
    form.schedule_time = `${String(scheduleHour.value).padStart(2, '0')}:${String(value).padStart(2, '0')}`
  },
})

function toggleWeekDay(day: number) {
  const index = form.week_days.indexOf(day)
  if (index >= 0) form.week_days.splice(index, 1)
  else form.week_days.push(day)
}

const DANGEROUS_NOTICE =
  'To ensure the security and stability of the server, the following commands should not be used in shell scripts: shutdown, init 0, mkfs, passwd, chpasswd, --stdin, mkfs.ext, mke2fs'

const dangerousNotice = computed(() => meta.value?.dangerous_command_notice || DANGEROUS_NOTICE)

// A client-side mirror of the server's scanner so the operator gets instant
// feedback; the API re-checks every script before it is stored.
const FORBIDDEN = ['shutdown', 'poweroff', 'halt', 'passwd', 'chpasswd', 'mkfs', 'mke2fs', 'mke4fs', 'mkswap', 'fdisk', 'parted']
const dangerousFindings = computed(() => {
  const findings: string[] = []
  const content = form.script_content || ''
  for (const segment of content.split(/[\n;|]+/)) {
    const text = segment.trim()
    if (!text || text.startsWith('#')) continue
    const tokens = text.match(/[A-Za-z0-9_./@:+-]+/g) || []
    let index = 0
    while (index < tokens.length && /^[A-Za-z_][A-Za-z0-9_]*=/.test(tokens[index])) index++
    while (index < tokens.length && ['sudo', 'doas', 'env', 'nohup', 'time', 'command', 'exec', 'nice', 'ionice', 'setsid', 'xargs'].includes(tokens[index])) {
      index++
      while (index < tokens.length && /^[A-Za-z_][A-Za-z0-9_]*=/.test(tokens[index])) index++
    }
    if (index >= tokens.length) continue
    const name = tokens[index].split('/').pop() || ''
    if (FORBIDDEN.includes(name)) {
      if (!findings.includes(name)) findings.push(name)
    } else if (name === 'init' && tokens[index + 1] === '0') {
      if (!findings.includes('init 0')) findings.push('init 0')
    }
  }
  if (content.includes('--stdin') && !findings.includes('--stdin')) findings.push('--stdin')
  return findings
})

// The preview mirrors the server-side schedule builder so the operator sees
// the exact cron expression before saving.
const previewSchedule = computed(() => {
  const minute = scheduleMinute.value
  const hour = scheduleHour.value
  switch (form.schedule_type) {
    case 'minute':
      return '* * * * *'
    case 'hour':
      return `${minute} * * * *`
    case 'day':
      return `${minute} ${hour} * * *`
    case 'week': {
      const days = form.week_days.length ? [...form.week_days].sort((a, b) => a - b) : [0]
      return `${minute} ${hour} * * ${days.join(',')}`
    }
    case 'month': {
      const days = form.month_days
        .split(/[,\s]+/)
        .filter(Boolean)
        .map(Number)
        .filter((n) => Number.isInteger(n) && n >= 1 && n <= 31)
        .sort((a, b) => a - b)
      return `${minute} ${hour} ${days.length ? days.join(',') : 1} * *`
    }
    case 'custom':
      return form.custom_schedule || '0 1 * * *'
    default:
      return '0 1 * * *'
  }
})

const previewDescription = computed(() => {
  const clock = form.schedule_time
  switch (form.schedule_type) {
    case 'minute':
      return 'Every minute'
    case 'hour':
      return `Hourly at ${clock}`
    case 'day':
      return `Daily at ${clock}`
    case 'week': {
      const days = form.week_days.length ? [...form.week_days].sort((a, b) => a - b) : [0]
      const names = days.map((d) => weekdays.find((w) => w.value === d)?.label || d)
      return `Weekly on ${names.join(', ')} at ${clock}`
    }
    case 'month': {
      const days = form.month_days.split(/[,\s]+/).filter(Boolean).join(', ') || '1'
      return `Monthly on ${days} at ${clock}`
    }
    case 'custom':
      return 'Custom cron expression'
    default:
      return ''
  }
})

// ---------------------------------------------------------------------------
// Loading
// ---------------------------------------------------------------------------
async function loadMeta() {
  try {
    meta.value = await apiFetch('/cron/meta')
  } catch (e: any) {
    // The meta endpoint is optional for the editor to work.
  }
}

async function loadJobs() {
  const params = new URLSearchParams()
  if (search.value.trim()) params.set('search', search.value.trim())
  if (categoryFilter.value) params.set('category', categoryFilter.value)
  const query = params.toString()
  jobs.value = await apiFetch(`/cron${query ? `?${query}` : ''}`)
}

async function loadScripts() {
  scripts.value = await apiFetch('/cron/scripts')
}

async function loadAll() {
  error.value = ''
  try {
    await Promise.all([loadJobs(), loadScripts(), loadMeta()])
  } catch (e: any) {
    error.value = e?.message || 'Could not load the cron module'
  }
}

// ---------------------------------------------------------------------------
// Task actions
// ---------------------------------------------------------------------------
function resetForm() {
  form.name = ''
  form.job_type = 'shell'
  form.schedule_type = 'day'
  form.schedule_time = '01:30'
  form.week_days = []
  form.month_days = '1'
  form.custom_schedule = '0 1 * * *'
  form.execute_user = 'root'
  form.script_type = 'bash'
  form.script_content = ''
  form.script_id = null
  form.multiple_executions = false
  form.backup_to = ''
  form.category = 'system'
  form.remark = ''
  form.is_enabled = true
  form.command_or_target = ''
}

function openTaskModal(mode: 'create' | 'edit', job?: any) {
  error.value = ''
  notice.value = ''
  taskModal.mode = mode
  taskModal.id = mode === 'edit' && job ? job.id : null
  if (mode === 'edit' && job) {
    form.name = job.name
    form.job_type = job.job_type
    form.schedule_type = job.schedule_type === 'custom' ? 'custom' : job.schedule_type
    form.schedule_time = job.schedule_time || '01:30'
    form.custom_schedule = job.schedule_type === 'custom' ? job.schedule : (job.schedule || '0 1 * * *')
    form.week_days = (job.week_days || '').split(/[,\s]+/).filter(Boolean).map(Number).filter(Number.isInteger)
    form.month_days = job.month_days || '1'
    form.execute_user = job.execute_user || 'root'
    form.script_type = job.script_type || 'bash'
    form.script_content = job.script_content || ''
    form.script_id = job.script_id ?? null
    form.multiple_executions = !!job.multiple_executions
    form.backup_to = job.backup_to || ''
    form.category = job.category || 'system'
    form.remark = job.remark || ''
    form.is_enabled = !!job.is_enabled
    form.command_or_target = job.command_or_target || ''
  } else {
    resetForm()
  }
  taskModal.open = true
}

async function saveTask() {
  if (!form.name.trim()) {
    error.value = 'Please enter task name'
    return
  }
  if (form.job_type === 'shell' && !form.script_content.trim() && !form.command_or_target.trim()) {
    error.value = 'Please enter script content'
    return
  }
  busy.value = true
  error.value = ''
  try {
    const payload: Record<string, any> = {
      name: form.name.trim(),
      job_type: form.job_type,
      schedule_type: form.schedule_type,
      schedule: form.schedule_type === 'custom' ? form.custom_schedule.trim() : undefined,
      schedule_time: form.schedule_time,
      week_days: form.week_days.join(','),
      month_days: form.month_days,
      execute_user: form.execute_user,
      script_type: form.script_type,
      script_content: form.script_content,
      script_id: form.script_id,
      multiple_executions: form.multiple_executions,
      backup_to: form.backup_to,
      category: form.category,
      remark: form.remark,
      is_enabled: form.is_enabled,
      command_or_target: form.command_or_target,
    }
    if (taskModal.mode === 'create') {
      await apiFetch('/cron', { method: 'POST', body: payload })
      notice.value = `Task "${form.name}" created`
    } else {
      await apiFetch(`/cron/${taskModal.id}`, { method: 'PUT', body: payload })
      notice.value = `Task "${form.name}" updated`
    }
    taskModal.open = false
    await loadAll()
  } catch (e: any) {
    error.value = e?.message || 'Could not save the task'
  } finally {
    busy.value = false
  }
}

async function runJob(job: any) {
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const result = await apiFetch(`/cron/${job.id}/run`, { method: 'POST' })
    notice.value = result.status === 'success'
      ? `Task "${job.name}" finished successfully`
      : `Task "${job.name}" failed: ${result.output || 'no output'}`
    await loadAll()
  } catch (e: any) {
    error.value = e?.message || 'Could not run the task'
  } finally {
    busy.value = false
  }
}

async function toggleJob(job: any) {
  try {
    await apiFetch(`/cron/${job.id}/toggle`, { method: 'POST' })
    await loadAll()
  } catch (e: any) {
    error.value = e?.message || 'Could not change the task status'
  }
}

// ---------------------------------------------------------------------------
// Script library actions
// ---------------------------------------------------------------------------
function openScriptModal(mode: 'create' | 'edit', script?: any) {
  error.value = ''
  notice.value = ''
  scriptModal.mode = mode
  if (mode === 'edit' && script) {
    scriptForm.name = script.name
    scriptForm.script_type = script.script_type
    scriptForm.return_type = script.return_type
    scriptForm.remark = script.remark || ''
    scriptForm.content = script.content || ''
    scriptModal.id = script.id
  } else {
    scriptForm.name = ''
    scriptForm.script_type = 'bash'
    scriptForm.return_type = 'string'
    scriptForm.remark = ''
    scriptForm.content = ''
    scriptModal.id = null
  }
  scriptModal.open = true
}

async function saveScript() {
  if (!scriptForm.name.trim()) {
    error.value = 'Please enter name'
    return
  }
  if (!scriptForm.content.trim()) {
    error.value = 'Please enter script content'
    return
  }
  busy.value = true
  error.value = ''
  try {
    if (scriptModal.mode === 'create') {
      await apiFetch('/cron/scripts', { method: 'POST', body: { ...scriptForm } })
      notice.value = `Script "${scriptForm.name}" created`
    } else {
      await apiFetch(`/cron/scripts/${scriptModal.id}`, { method: 'PUT', body: { ...scriptForm } })
      notice.value = `Script "${scriptForm.name}" updated`
    }
    scriptModal.open = false
    await loadAll()
  } catch (e: any) {
    error.value = e?.message || 'Could not save the script'
  } finally {
    busy.value = false
  }
}

async function runScript(script: any) {
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const result = await apiFetch(`/cron/scripts/${script.id}/run`, { method: 'POST' })
    notice.value = result.status === 'success'
      ? `Script "${script.name}" finished successfully`
      : `Script "${script.name}" failed: ${result.output || 'no output'}`
    await loadAll()
  } catch (e: any) {
    error.value = e?.message || 'Could not run the script'
  } finally {
    busy.value = false
  }
}

function chooseScript(script: any) {
  form.script_content = script.content || ''
  form.script_type = script.script_type || 'bash'
  form.script_id = script.id
  scriptPicker.open = false
}

// ---------------------------------------------------------------------------
// Logs
// ---------------------------------------------------------------------------
async function openLogModal(kind: 'job' | 'script', item: any) {
  logModal.open = true
  logModal.title = item.name
  logModal.entries = []
  try {
    const path = kind === 'job'
      ? `/cron/${item.id}/logs`
      : `/cron/logs?script_id=${item.id}`
    logModal.entries = await apiFetch(path)
  } catch (e: any) {
    error.value = e?.message || 'Could not load the log'
  }
}

// ---------------------------------------------------------------------------
// Delete
// ---------------------------------------------------------------------------
function confirmDelete(kind: 'job' | 'script', item: any) {
  deleteTarget.value = { kind, item }
}

async function performDelete() {
  if (!deleteTarget.value) return
  busy.value = true
  try {
    const { kind, item } = deleteTarget.value
    if (kind === 'job') await apiFetch(`/cron/${item.id}`, { method: 'DELETE' })
    else await apiFetch(`/cron/scripts/${item.id}`, { method: 'DELETE' })
    notice.value = `${kind === 'job' ? 'Task' : 'Script'} "${item.name}" deleted`
    deleteTarget.value = null
    await loadAll()
  } catch (e: any) {
    error.value = e?.message || 'Could not delete'
  } finally {
    busy.value = false
  }
}

// ---------------------------------------------------------------------------
// Import / export
// ---------------------------------------------------------------------------
function exportTasks() {
  apiFetch('/cron/export')
    .then((payload: any) => {
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = `nexopanel-cron-${new Date().toISOString().slice(0, 10)}.json`
      link.click()
      URL.revokeObjectURL(url)
      notice.value = 'Cron configuration exported'
    })
    .catch((e: any) => { error.value = e?.message || 'Could not export the configuration' })
}

function pickImportFile() {
  importInput.value?.click()
}

async function importTasks(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  error.value = ''
  try {
    const payload = JSON.parse(await file.text())
    const result = await apiFetch('/cron/import', {
      method: 'POST',
      body: { tasks: payload.tasks || [], scripts: payload.scripts || [] },
    })
    notice.value = `Imported ${result.imported_tasks} task(s) and ${result.imported_scripts} script(s)`
    await loadAll()
  } catch (e: any) {
    error.value = e?.message || 'Could not import the configuration'
  } finally {
    input.value = ''
  }
}

onMounted(loadAll)
</script>
