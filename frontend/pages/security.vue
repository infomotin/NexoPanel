<template>
  <div class="bg-white rounded-lg border border-slate-200 shadow-sm flex min-h-[calc(100vh-7.5rem)] overflow-hidden text-xs">
    <!-- Left Navigation Sidebar -->
    <aside class="w-52 shrink-0 border-r border-slate-200 bg-slate-50/70 py-3 flex flex-col justify-between">
      <div>
        <div class="px-4 pb-3 mb-2 border-b border-slate-200">
          <div class="flex items-center gap-2 font-bold text-slate-900 text-sm">
            <ShieldAlert class="w-4 h-4 text-emerald-600" />
            <span>Security</span>
          </div>
          <p class="text-[10px] text-slate-500 mt-0.5 font-medium">Posture · Firewall · SSH · Intrusion</p>
        </div>

        <nav class="space-y-0.5">
          <button
            v-for="item in navSections"
            :key="item.key"
            @click="switchSection(item.key)"
            :class="activeSection === item.key ? 'text-emerald-700 bg-emerald-50/80 border-r-2 border-emerald-600 font-semibold' : 'text-slate-600 hover:text-slate-900 hover:bg-slate-100'"
            class="w-full flex items-center gap-2 text-left px-4 py-2.5 transition-colors"
          >
            <component :is="item.icon" class="w-3.5 h-3.5" />
            <span class="truncate">{{ item.label }}</span>
            <span
              v-if="item.key === 'risks' && overview?.risk_count"
              class="ml-auto px-1.5 py-0.5 rounded-full bg-rose-100 text-rose-700 text-[10px] font-semibold"
            >{{ overview.risk_count }}</span>
            <span
              v-else-if="item.key === 'rules' && rules.length"
              class="ml-auto px-1.5 py-0.5 rounded-full bg-slate-200/80 text-slate-700 text-[10px] font-medium"
            >{{ rules.length }}</span>
            <span
              v-else-if="item.key === 'trusted' && trustedIps.length"
              class="ml-auto px-1.5 py-0.5 rounded-full bg-emerald-100 text-emerald-700 text-[10px] font-semibold"
            >{{ trustedIps.length }}</span>
          </button>
        </nav>
      </div>

      <!-- Security posture widget -->
      <div class="mx-3 mt-4 space-y-2">
        <div class="rounded border border-slate-200 bg-white p-2.5 space-y-1.5 shadow-2xs">
          <div class="flex items-center justify-between">
            <span class="text-[10px] font-medium text-slate-500">Protection</span>
            <span class="inline-flex items-center gap-1 text-[10px] font-semibold" :class="healthyCount === protectionCount ? 'text-emerald-600' : 'text-amber-600'">
              <span class="w-2 h-2 rounded-full" :class="healthyCount === protectionCount ? 'bg-emerald-500' : 'bg-amber-500'"></span>
              {{ healthyCount }}/{{ protectionCount }} healthy
            </span>
          </div>
          <div class="text-[10px] text-slate-600 flex justify-between">
            <span>Open risks:</span>
            <span class="font-semibold" :class="overview?.risk_count ? 'text-rose-600' : 'text-emerald-600'">{{ overview?.risk_count ?? '—' }}</span>
          </div>
          <div class="text-[10px] text-slate-600 flex justify-between">
            <span>SSH failures (24h):</span>
            <span class="font-semibold text-amber-600">{{ overview?.events?.failures_24h ?? '—' }}</span>
          </div>
        </div>
        <button
          @click="load()"
          :disabled="busy === 'load'"
          class="w-full flex items-center justify-center gap-1.5 rounded border bg-white py-1.5 px-2 text-[11px] font-medium text-slate-600 border-slate-200 hover:bg-slate-50 disabled:opacity-50"
        >
          <RefreshCw class="w-3 h-3" />
          <span>Refresh Posture</span>
        </button>
      </div>
    </aside>

    <!-- Main Content Area -->
    <div class="flex-1 p-5 flex flex-col min-w-0 overflow-y-auto">
      <!-- Top Action Bar -->
      <div class="flex flex-wrap items-start justify-between gap-3 pb-3 mb-4 border-b border-slate-200">
        <div>
          <div class="flex items-center gap-2">
            <h1 class="text-sm font-bold text-slate-900">{{ sectionTitle }}</h1>
            <span
              v-if="activeSection === 'overview'"
              class="px-2 py-0.5 rounded bg-slate-100 text-slate-600 text-[10px] font-semibold"
            >{{ overview?.ssh?.service || 'unknown' }} ssh</span>
          </div>
          <p class="text-[11px] text-slate-500 mt-0.5">{{ sectionSubtitle }}</p>
        </div>
      </div>

      <div v-if="error" class="mb-3 rounded border border-rose-200 bg-rose-50 px-3 py-2 text-[11px] text-rose-700 font-medium">
        {{ error }}
      </div>

      <!-- ============================ OVERVIEW ============================ -->
      <div v-if="activeSection === 'overview'" class="space-y-4">
        <div class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-3">
          <div
            v-for="p in overview?.protections || []"
            :key="p.key"
            class="np-card p-3 space-y-1.5"
            :class="p.healthy ? 'border-emerald-200' : 'border-amber-200'"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="text-[11px] font-bold text-slate-800">{{ p.name }}</span>
              <span
                class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                :class="p.healthy ? 'bg-emerald-50 text-emerald-700' : 'bg-amber-50 text-amber-700'"
              >{{ p.status }}</span>
            </div>
            <p class="text-[10px] text-slate-500 leading-relaxed">{{ p.detail }}</p>
          </div>
        </div>

        <div class="grid grid-cols-1 xl:grid-cols-2 gap-4">
          <!-- Recommended actions -->
          <div class="np-card overflow-hidden">
            <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex items-center justify-between">
              <span>Recommended Actions</span>
              <span class="text-[10px] text-slate-500">{{ overview?.risks?.length || 0 }} item(s)</span>
            </div>
            <div v-if="overview?.risks?.length" class="divide-y divide-slate-100">
              <div v-for="(risk, idx) in overview.risks" :key="idx" class="px-4 py-3 flex gap-3">
                <span
                  class="mt-0.5 px-1.5 py-0.5 rounded text-[9px] font-bold uppercase h-fit shrink-0"
                  :class="risk.severity === 'high' || risk.severity === 'critical' ? 'bg-rose-50 text-rose-700' : 'bg-amber-50 text-amber-700'"
                >{{ risk.severity }}</span>
                <div class="min-w-0">
                  <p class="text-[11px] font-bold text-slate-800">{{ risk.title }}</p>
                  <p class="text-[10px] text-slate-500 mt-0.5">{{ risk.detail }}</p>
                  <p class="text-[10px] text-emerald-700 font-medium mt-1">{{ risk.action }}</p>
                </div>
              </div>
            </div>
            <div v-else class="px-4 py-6 text-center text-[11px] text-slate-400">
              No open risks detected.
            </div>
          </div>

          <!-- Recent security events -->
          <div class="np-card overflow-hidden">
            <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs">Recent Security Events</div>
            <div v-if="overview?.events?.recent?.length" class="max-h-80 overflow-y-auto divide-y divide-slate-100">
              <div v-for="(e, idx) in overview.events.recent" :key="idx" class="px-4 py-2.5 flex items-center gap-2">
                <span
                  class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase shrink-0"
                  :class="e.status === 'success' ? 'bg-emerald-50 text-emerald-700' : 'bg-amber-50 text-amber-700'"
                >{{ e.status === 'success' ? 'OK' : 'Failed' }}</span>
                <span class="font-mono text-[10px] text-slate-700 truncate">{{ e.ip }}</span>
                <span class="text-[10px] text-slate-500 truncate">user {{ e.user }}</span>
                <span v-if="e.count > 1" class="px-1.5 py-0.5 rounded bg-rose-50 text-rose-700 text-[9px] font-bold">×{{ e.count }}</span>
                <span class="ml-auto text-[10px] text-slate-400 font-mono shrink-0">{{ formatDate(e.timestamp) }}</span>
              </div>
            </div>
            <div v-else class="px-4 py-6 text-center text-[11px] text-slate-400">No recent authentication events.</div>
          </div>
        </div>
      </div>

      <!-- ============================ FIREWALL ============================ -->
      <div v-if="activeSection === 'firewall'" class="space-y-4">
        <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
          <div class="np-card p-3 flex items-center justify-between gap-2">
            <div>
              <p class="text-[10px] text-slate-500 font-medium">Host Firewall</p>
              <p class="text-[11px] font-bold" :class="fwStatus.active ? 'text-emerald-700' : 'text-rose-700'">
                {{ fwStatus.active ? 'Enforcing' : 'Disabled' }}
              </p>
            </div>
            <button
              type="button"
              role="switch"
              :aria-checked="!!fwStatus.active"
              :disabled="busy === 'toggle_ufw'"
              @click="toggleUfw(!fwStatus.active)"
              :class="fwStatus.active ? 'bg-emerald-600' : 'bg-slate-300'"
              class="relative h-5 w-9 shrink-0 rounded-full transition-colors disabled:opacity-50"
            >
              <span
                :class="fwStatus.active ? 'translate-x-4' : 'translate-x-0.5'"
                class="absolute left-0 top-0.5 h-4 w-4 rounded-full bg-white shadow transition-transform"
              />
            </button>
          </div>

          <div class="np-card p-3 flex items-center justify-between gap-2">
            <div>
              <p class="text-[10px] text-slate-500 font-medium">Block ICMP</p>
              <p class="text-[11px] font-bold" :class="fwStatus.icmp_blocked ? 'text-rose-700' : 'text-emerald-700'">
                {{ fwStatus.icmp_blocked ? 'Blocked' : 'Allowed' }}
              </p>
            </div>
            <button
              type="button"
              role="switch"
              :aria-checked="!!fwStatus.icmp_blocked"
              :disabled="busy === 'toggle_icmp'"
              @click="toggleIcmp(!fwStatus.icmp_blocked)"
              :class="fwStatus.icmp_blocked ? 'bg-rose-600' : 'bg-slate-300'"
              class="relative h-5 w-9 shrink-0 rounded-full transition-colors disabled:opacity-50"
            >
              <span
                :class="fwStatus.icmp_blocked ? 'translate-x-4' : 'translate-x-0.5'"
                class="absolute left-0 top-0.5 h-4 w-4 rounded-full bg-white shadow transition-transform"
              />
            </button>
          </div>

          <div class="np-card p-3">
            <p class="text-[10px] text-slate-500 font-medium">Rules</p>
            <p class="text-[11px] font-bold text-slate-800">
              {{ rules.length }} port rule(s) · {{ ipRuleCount }} IP rule(s)
            </p>
          </div>
        </div>

        <div
          v-if="liveRuleSourceWarning"
          class="rounded border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] text-amber-800"
        >
          {{ liveRuleSourceWarning }}
        </div>

        <!-- Toolbar -->
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="relative w-64">
            <Search class="w-3.5 h-3.5 text-slate-400 absolute left-2.5 top-1/2 -translate-y-1/2" />
            <input v-model="rulesSearch" placeholder="Search port, IP or comment..." class="np-input pl-8" />
          </div>
          <div class="flex flex-wrap items-center gap-1.5">
            <div class="flex items-center gap-1.5">
              <button
                v-for="f in ['all', 'allow', 'deny', 'reject']"
                :key="f"
                @click="rulesActionFilter = f"
                :class="rulesActionFilter === f ? 'bg-slate-800 text-white font-medium' : 'bg-slate-100 text-slate-600 hover:bg-slate-200'"
                class="px-2.5 py-1 rounded text-[11px] uppercase transition-colors"
              >{{ f }}</button>
            </div>
            <button @click="exportRules" class="np-btn-secondary inline-flex items-center gap-1.5">
              <Download class="w-3.5 h-3.5" /><span>Export</span>
            </button>
            <button
              @click="importInput?.click()"
              :disabled="!liveRuleMutationsAvailable"
              class="np-btn-secondary inline-flex items-center gap-1.5 disabled:opacity-50"
            >
              <Upload class="w-3.5 h-3.5" /><span>Import</span>
            </button>
            <input ref="importInput" type="file" accept="application/json,.json" class="hidden" @change="importRules" />
            <button
              v-if="selectedRuleIds.length"
              @click="batchDelete"
              :disabled="!liveRuleMutationsAvailable"
              class="np-btn-danger inline-flex items-center gap-1.5 disabled:opacity-50"
            >
              <Trash2 class="w-3.5 h-3.5" /><span>Delete ({{ selectedRuleIds.length }})</span>
            </button>
            <button
              @click="openRuleModal()"
              :disabled="!liveRuleMutationsAvailable"
              class="np-btn-primary inline-flex items-center gap-1.5 disabled:opacity-50"
            >
              <Plus class="w-3.5 h-3.5" /><span>Add Rule</span>
            </button>
          </div>
        </div>

        <!-- Rules table -->
        <div class="np-card overflow-hidden">
          <table class="np-table">
            <thead>
              <tr>
                <th class="w-8"><input type="checkbox" :checked="allSelected" @change="toggleAll" /></th>
                <th>Action</th>
                <th>Port / Range</th>
                <th>Protocol</th>
                <th>Source IP / Subnet</th>
                <th>Description</th>
                <th>Created</th>
                <th class="text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in filteredRules" :key="r.id" class="hover:bg-slate-50/70">
                <td><input v-model="selectedRuleIds" type="checkbox" :value="r.id" /></td>
                <td>
                  <span
                    :class="r.action === 'allow' ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700'"
                    class="px-2 py-0.5 rounded uppercase text-[10px] font-bold"
                  >{{ r.action }}</span>
                </td>
                <td class="font-mono font-bold text-slate-900">{{ r.port }}</td>
                <td class="uppercase font-mono text-slate-600">{{ r.protocol }}</td>
                <td class="font-mono text-slate-700">{{ r.source_ip }}</td>
                <td class="text-slate-600">{{ r.comment || '—' }}</td>
                <td class="text-[10px] text-slate-400">{{ formatDate(r.created_at) }}</td>
                <td class="text-right whitespace-nowrap">
                  <button
                    @click="openRuleModal(r)"
                    :disabled="!liveRuleMutationsAvailable"
                    class="text-emerald-600 hover:text-emerald-800 hover:underline font-semibold mr-3 disabled:opacity-40"
                  >Edit</button>
                  <button
                    @click="deleteRule(r.id)"
                    :disabled="!liveRuleMutationsAvailable"
                    class="text-rose-600 hover:text-rose-800 hover:underline disabled:opacity-40"
                  >Delete</button>
                </td>
              </tr>
              <tr v-if="!filteredRules.length">
                <td colspan="8" class="text-center py-6 text-slate-400">No firewall rules match the current filters.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- ============================ SSH ============================ -->
      <div v-if="activeSection === 'ssh'" class="space-y-4">
        <div class="grid grid-cols-2 lg:grid-cols-4 gap-3">
          <div class="np-card p-3">
            <p class="text-[10px] text-slate-500 font-medium">Successful logins</p>
            <p class="text-lg font-bold text-emerald-700">{{ sshLogs?.totals?.success ?? 0 }}</p>
          </div>
          <div class="np-card p-3">
            <p class="text-[10px] text-slate-500 font-medium">Failed logins</p>
            <p class="text-lg font-bold text-rose-700">{{ sshLogs?.totals?.failure ?? 0 }}</p>
          </div>
          <div class="np-card p-3">
            <p class="text-[10px] text-slate-500 font-medium">Today (S / F)</p>
            <p class="text-lg font-bold text-slate-800">
              {{ sshLogs?.today?.success ?? 0 }} <span class="text-slate-300">/</span> <span class="text-rose-600">{{ sshLogs?.today?.failure ?? 0 }}</span>
            </p>
          </div>
          <div class="np-card p-3">
            <p class="text-[10px] text-slate-500 font-medium">Last 7 days (S / F)</p>
            <p class="text-lg font-bold text-slate-800">
              {{ sshLogs?.last_7_days?.success ?? 0 }} <span class="text-slate-300">/</span> <span class="text-rose-600">{{ sshLogs?.last_7_days?.failure ?? 0 }}</span>
            </p>
          </div>
        </div>

        <div class="grid grid-cols-1 xl:grid-cols-2 gap-4">
          <!-- SSH settings -->
          <div class="np-card p-4 space-y-3">
            <div class="flex items-center justify-between border-b border-slate-200 pb-2">
              <h2 class="text-xs font-bold text-slate-800">SSH Basic Settings</h2>
              <span
                class="px-2 py-0.5 rounded text-[10px] font-semibold"
                :class="sshSettings.service === 'active' ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700'"
              >{{ sshSettings.service || 'unknown' }}</span>
            </div>

            <div class="space-y-3">
              <div>
                <label class="block text-[11px] font-semibold text-slate-700 mb-1">SSH Port</label>
                <input v-model.number="sshForm.port" type="number" min="1" max="65535" class="np-input" />
                <span class="text-[10px] text-slate-400">Port used by the SSH protocol. The default value is 22.</span>
              </div>

              <div class="flex items-center justify-between gap-2">
                <div>
                  <label class="block text-[11px] font-semibold text-slate-700">SSH Password Login</label>
                  <span class="text-[10px] text-slate-400">Allow SSH login with password</span>
                </div>
                <button
                  type="button"
                  role="switch"
                  :aria-checked="!!sshForm.password_authentication"
                  @click="sshForm.password_authentication = !sshForm.password_authentication"
                  :class="sshForm.password_authentication ? 'bg-emerald-600' : 'bg-slate-300'"
                  class="relative h-5 w-9 shrink-0 rounded-full transition-colors"
                >
                  <span
                    :class="sshForm.password_authentication ? 'translate-x-4' : 'translate-x-0.5'"
                    class="absolute left-0 top-0.5 h-4 w-4 rounded-full bg-white shadow transition-transform"
                  />
                </button>
              </div>

              <div class="flex items-center justify-between gap-2">
                <div>
                  <label class="block text-[11px] font-semibold text-slate-700">SSH Key Login</label>
                  <span class="text-[10px] text-slate-400">Allow SSH login with key</span>
                </div>
                <button
                  type="button"
                  role="switch"
                  :aria-checked="!!sshForm.pubkey_authentication"
                  @click="sshForm.pubkey_authentication = !sshForm.pubkey_authentication"
                  :class="sshForm.pubkey_authentication ? 'bg-emerald-600' : 'bg-slate-300'"
                  class="relative h-5 w-9 shrink-0 rounded-full transition-colors"
                >
                  <span
                    :class="sshForm.pubkey_authentication ? 'translate-x-4' : 'translate-x-0.5'"
                    class="absolute left-0 top-0.5 h-4 w-4 rounded-full bg-white shadow transition-transform"
                  />
                </button>
              </div>

              <div>
                <label class="block text-[11px] font-semibold text-slate-700 mb-1">Root Login Settings</label>
                <select v-model="sshForm.permit_root_login" class="np-input">
                  <option value="yes">yes - keys and passwords</option>
                  <option value="prohibit-password">prohibit-password - keys only</option>
                  <option value="no">no - disabled</option>
                  <option value="forced-commands-only">forced-commands-only</option>
                </select>
              </div>

              <div>
                <label class="block text-[11px] font-semibold text-slate-700 mb-1">Max Authentication Tries</label>
                <input v-model.number="sshForm.max_auth_tries" type="number" min="1" max="100" class="np-input" />
              </div>

              <label class="flex items-start gap-2 text-[10px] text-slate-600 bg-amber-50 border border-amber-200 rounded p-2">
                <input v-model="sshForm.acknowledge_lockout_risk" type="checkbox" class="mt-0.5" />
                <span>
                  I confirm that key-based access works. Disabling password or key authentication can lock out
                  every remote session to this host.
                </span>
              </label>

              <div class="flex justify-end gap-2 pt-1">
                <button @click="loadSsh" class="np-btn-secondary">Reset</button>
                <button @click="saveSsh" :disabled="busy === 'save_ssh'" class="np-btn-primary">
                  {{ busy === 'save_ssh' ? 'Saving...' : 'Save' }}
                </button>
              </div>
            </div>
          </div>

          <!-- SSH login records -->
          <div class="np-card overflow-hidden">
            <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex items-center justify-between">
              <span>SSH Login Records</span>
              <span class="text-[10px] text-slate-500">{{ sshLogs?.unique_source_ips ?? 0 }} unique source IP(s)</span>
            </div>
            <div class="max-h-[26rem] overflow-y-auto">
              <table class="np-table">
                <thead class="sticky top-0 bg-white">
                  <tr>
                    <th>IP</th>
                    <th>Time</th>
                    <th>Port</th>
                    <th>Status</th>
                    <th>Username</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(e, idx) in sshLogs?.events || []" :key="idx" class="hover:bg-slate-50/70">
                    <td class="font-mono text-[10px]">{{ e.ip }}</td>
                    <td class="font-mono text-[10px] text-slate-500">{{ formatDate(e.timestamp) }}</td>
                    <td class="font-mono text-[10px]">{{ e.port }}</td>
                    <td>
                      <span
                        class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                        :class="e.status === 'success' ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700'"
                      >{{ e.status }}</span>
                    </td>
                    <td class="font-mono text-[10px]">{{ e.user }}</td>
                  </tr>
                  <tr v-if="!sshLogs?.events?.length">
                    <td colspan="5" class="text-center py-6 text-slate-400">No SSH login records available.</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>

        <!-- Top offenders -->
        <div v-if="sshLogs?.top_offenders?.length" class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs">Top Attack Sources</div>
          <table class="np-table">
            <thead><tr><th>IP Address</th><th class="text-right">Failed Attempts</th><th class="text-right">Action</th></tr></thead>
            <tbody>
              <tr v-for="o in sshLogs.top_offenders" :key="o.ip" class="hover:bg-slate-50/70">
                <td class="font-mono text-[10px] font-bold text-slate-800">{{ o.ip }}</td>
                <td class="text-right font-mono text-[10px] text-rose-600 font-bold">{{ o.count }}</td>
                <td class="text-right">
                  <button
                    v-if="!isTrusted(o.ip)"
                    @click="trustIp(o.ip, 'Blocked attacker')"
                    class="text-emerald-600 hover:text-emerald-800 hover:underline font-semibold mr-3"
                  >Trust</button>
                  <button
                    @click="banIp(o.ip)"
                    class="text-rose-600 hover:text-rose-800 hover:underline font-semibold"
                  >Ban</button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- ============================ TRUSTED IPS ============================ -->
      <div v-if="activeSection === 'trusted'" class="space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <p class="text-[11px] text-slate-600 max-w-2xl">
            Trusted addresses are never blocked by intrusion protection. Use this for your own management address
            so a brute-force lockout cannot lock you out of your own server.
          </p>
          <div class="flex items-center gap-1.5">
            <button @click="applyTrusted" :disabled="busy === 'apply_trusted'" class="np-btn-secondary inline-flex items-center gap-1.5">
              <ShieldCheck class="w-3.5 h-3.5" /><span>{{ busy === 'apply_trusted' ? 'Applying...' : 'Apply to Fail2Ban' }}</span>
            </button>
            <button @click="showAddTrustedModal = true" class="np-btn-primary inline-flex items-center gap-1.5">
              <Plus class="w-3.5 h-3.5" /><span>Add Trusted IP</span>
            </button>
          </div>
        </div>

        <div class="np-card overflow-hidden">
          <table class="np-table">
            <thead>
              <tr><th>IP Address</th><th>Label</th><th>Comment</th><th>Added</th><th class="text-right">Actions</th></tr>
            </thead>
            <tbody>
              <tr v-for="t in trustedIps" :key="t.id" class="hover:bg-slate-50/70">
                <td class="font-mono font-bold text-slate-900">{{ t.ip }}</td>
                <td class="text-slate-700">{{ t.label || '—' }}</td>
                <td class="text-slate-500">{{ t.comment || '—' }}</td>
                <td class="text-[10px] text-slate-400">{{ formatDate(t.created_at) }}</td>
                <td class="text-right">
                  <button @click="removeTrusted(t.id)" class="text-rose-600 hover:text-rose-800 hover:underline">Delete</button>
                </td>
              </tr>
              <tr v-if="!trustedIps.length">
                <td colspan="5" class="text-center py-6 text-slate-400">
                  No trusted addresses yet. Add your management IP so it is never blocked.
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="np-card p-3 bg-slate-50/60">
          <p class="text-[10px] text-slate-600 leading-relaxed">
            <span class="font-semibold text-slate-700">How it works:</span>
            the panel stores the trusted list and pushes it into every active Fail2Ban jail as an
            <span class="font-mono">ignoreip</span> entry. Applying the list is a runtime operation, so it takes
            effect immediately without restarting the jail. The panel database remains the source of truth; re-apply
            the list after a Fail2Ban restart to restore the runtime exemptions.
          </p>
        </div>
      </div>

      <!-- ============================ EVENTS ============================ -->
      <div v-if="activeSection === 'events'" class="space-y-4">
        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs">Panel Login History</div>
          <table class="np-table">
            <thead>
              <tr><th>Timestamp</th><th>Username</th><th>IP</th><th>Status</th><th>Method</th></tr>
            </thead>
            <tbody>
              <tr v-for="l in panelLogins" :key="l.id" class="hover:bg-slate-50/70">
                <td class="font-mono text-[10px] text-slate-500">{{ formatDate(l.timestamp) }}</td>
                <td class="font-medium text-slate-800">{{ l.username }}</td>
                <td class="font-mono text-[10px]">{{ l.source_ip }}</td>
                <td>
                  <span
                    class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                    :class="l.status === 'success' ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700'"
                  >{{ l.status }}</span>
                </td>
                <td class="text-[10px] text-slate-500">{{ l.method }}</td>
              </tr>
              <tr v-if="!panelLogins.length">
                <td colspan="5" class="text-center py-6 text-slate-400">No panel login records available.</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs">SSH Authentication Events</div>
          <div class="max-h-[30rem] overflow-y-auto">
            <table class="np-table">
              <thead class="sticky top-0 bg-white">
                <tr><th>Timestamp</th><th>IP</th><th>User</th><th>Port</th><th>Method</th><th>Status</th></tr>
              </thead>
              <tbody>
                <tr v-for="(e, idx) in sshLogs?.events || []" :key="idx" class="hover:bg-slate-50/70">
                  <td class="font-mono text-[10px] text-slate-500">{{ formatDate(e.timestamp) }}</td>
                  <td class="font-mono text-[10px] font-semibold text-slate-800">{{ e.ip }}</td>
                  <td class="font-mono text-[10px]">{{ e.user }}</td>
                  <td class="font-mono text-[10px]">{{ e.port }}</td>
                  <td class="text-[10px] text-slate-500">{{ e.method }}</td>
                  <td>
                    <span
                      class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                      :class="e.status === 'success' ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700'"
                    >{{ e.status }}</span>
                  </td>
                </tr>
                <tr v-if="!sshLogs?.events?.length">
                  <td colspan="6" class="text-center py-6 text-slate-400">No SSH authentication events available.</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <!-- ============================ AUDIT TRAIL ============================ -->
      <div v-if="activeSection === 'audit'" class="space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <p class="text-[11px] text-slate-600 max-w-2xl">
            Every privileged action performed through the panel is recorded with the actor, the source address
            and the affected resource.
          </p>
          <div class="flex items-center gap-1.5">
            <div class="relative w-56">
              <Search class="w-3.5 h-3.5 text-slate-400 absolute left-2.5 top-1/2 -translate-y-1/2" />
              <input v-model="auditSearch" placeholder="Search action, actor or target..." class="np-input pl-8" />
            </div>
            <button @click="loadAudit" class="np-btn-secondary inline-flex items-center gap-1.5">
              <RefreshCw class="w-3.5 h-3.5" /><span>Refresh</span>
            </button>
          </div>
        </div>

        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex items-center justify-between">
            <span>Audit Trail</span>
            <span class="text-[10px] text-slate-500">{{ filteredAuditLogs.length }} of {{ auditLogs.length }} record(s)</span>
          </div>
          <div class="max-h-[36rem] overflow-y-auto">
            <table class="np-table">
              <thead class="sticky top-0 bg-white">
                <tr>
                  <th>Timestamp</th>
                  <th>Actor</th>
                  <th>Source IP</th>
                  <th>Action</th>
                  <th>Target</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="l in filteredAuditLogs" :key="l.id" class="hover:bg-slate-50/70">
                  <td class="font-mono text-[10px] text-slate-500 whitespace-nowrap">{{ formatDate(l.timestamp) }}</td>
                  <td class="font-medium text-slate-800 whitespace-nowrap">{{ l.actor_username || 'system' }}</td>
                  <td class="font-mono text-[10px]">{{ l.source_ip || '—' }}</td>
                  <td class="font-mono text-[10px] text-emerald-700">{{ l.action }}</td>
                  <td class="font-mono text-[10px] text-slate-500 truncate max-w-[16rem]">{{ l.target_resource || '—' }}</td>
                  <td>
                    <span
                      class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                      :class="l.status === 'success' ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700'"
                    >{{ l.status }}</span>
                  </td>
                </tr>
                <tr v-if="!filteredAuditLogs.length">
                  <td colspan="6" class="text-center py-6 text-slate-400">No audit records match the current filter.</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <!-- ============================ ACCOUNT ============================ -->
      <div v-if="activeSection === 'account'" class="space-y-4">
        <div class="np-card p-4 space-y-3 max-w-2xl">
          <div class="flex items-center justify-between">
            <div>
              <h2 class="text-xs font-bold text-slate-800">Two-Factor Authentication (TOTP RFC 6238)</h2>
              <p class="text-[11px] text-slate-500">Protect your account with an authenticator app and single-use recovery codes.</p>
            </div>
            <button v-if="!auth.user?.totp_enabled" @click="start2fa" class="np-btn-primary">Enable 2FA</button>
            <button v-else @click="disable2fa" class="np-btn-danger">Disable 2FA</button>
          </div>

          <div v-if="totpSetup" class="p-3 bg-slate-50 border border-slate-200 rounded flex gap-4 items-center">
            <img :src="totpSetup.qr_data_url" alt="TOTP QR" class="w-32 h-32 border bg-white p-1" />
            <div class="space-y-2 text-xs">
              <p>Scan QR code and enter the 6-digit verification code:</p>
              <input v-model="totpCode" placeholder="123456" class="np-input w-40" />
              <button @click="confirm2fa" class="np-btn-primary">Verify & Activate</button>
            </div>
          </div>

          <div v-if="recoveryCodes.length" class="p-3 bg-amber-50 border border-amber-200 rounded text-xs">
            <p class="font-bold text-amber-800 mb-1">Save these single-use recovery codes securely:</p>
            <div class="font-mono grid grid-cols-4 gap-1">{{ recoveryCodes.join('  ') }}</div>
          </div>

          <p v-if="auth.user?.totp_enabled" class="text-[11px] text-emerald-700 font-medium">
            Two-factor authentication is active for this account.
          </p>
        </div>
      </div>
    </div>

    <!-- MODAL: ADD / EDIT RULE -->
    <div v-if="showRuleModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg p-5 w-full max-w-md space-y-4 shadow-xl">
        <div class="flex items-center justify-between border-b border-slate-200 pb-2">
          <h3 class="text-sm font-bold text-slate-900">{{ editingRuleId ? 'Edit Firewall Rule' : 'Add Firewall Rule' }}</h3>
          <button @click="showRuleModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>

        <div class="space-y-3">
          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">Port or Port Range</label>
            <input v-model="ruleForm.port" placeholder="e.g. 80, 443, or 8000:8100" class="np-input" />
            <span class="text-[10px] text-slate-400">Single port (80) or range (8000:8100). Use 'any' for all ports.</span>
          </div>

          <div class="grid grid-cols-2 gap-2">
            <div>
              <label class="block text-[11px] font-semibold text-slate-700 mb-1">Protocol</label>
              <select v-model="ruleForm.protocol" class="np-input">
                <option value="tcp">TCP</option>
                <option value="udp">UDP</option>
                <option value="any">Any (TCP + UDP)</option>
              </select>
            </div>
            <div>
              <label class="block text-[11px] font-semibold text-slate-700 mb-1">Action</label>
              <select v-model="ruleForm.action" class="np-input font-semibold">
                <option value="allow">ALLOW (Accept)</option>
                <option value="deny">DENY (Drop)</option>
                <option value="reject">REJECT (Reject)</option>
              </select>
            </div>
          </div>

          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">Source IP or Subnet (Optional)</label>
            <input v-model="ruleForm.source_ip" placeholder="any or 198.51.100.23 or 10.0.0.0/24" class="np-input" />
            <span class="text-[10px] text-slate-400">Leave 'any' for worldwide access, or restrict to a specific IP/CIDR.</span>
          </div>

          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">Comment / Label</label>
            <input v-model="ruleForm.comment" placeholder="e.g. HTTPS Web Traffic" class="np-input" />
          </div>
        </div>

        <div class="flex justify-end gap-2 pt-2 border-t border-slate-100">
          <button @click="showRuleModal = false" class="np-btn-secondary">Cancel</button>
          <button @click="saveRule" :disabled="busy === 'save_rule'" class="np-btn-primary">
            {{ busy === 'save_rule' ? 'Saving...' : editingRuleId ? 'Save Changes' : 'Create Rule' }}
          </button>
        </div>
      </div>
    </div>

    <!-- MODAL: ADD TRUSTED IP -->
    <div v-if="showAddTrustedModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg p-5 w-full max-w-md space-y-4 shadow-xl">
        <div class="flex items-center justify-between border-b border-slate-200 pb-2">
          <h3 class="text-sm font-bold text-slate-900">Add Trusted Address</h3>
          <button @click="showAddTrustedModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>

        <div class="space-y-3">
          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">IP Address</label>
            <input v-model="trustedForm.ip" placeholder="203.55.176.101" class="np-input font-mono" />
            <span class="text-[10px] text-slate-400">A single IPv4 or IPv6 address.</span>
          </div>
          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">Label</label>
            <input v-model="trustedForm.label" placeholder="e.g. Office" class="np-input" />
          </div>
          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">Comment</label>
            <input v-model="trustedForm.comment" placeholder="Why this address is trusted" class="np-input" />
          </div>
        </div>

        <div class="flex justify-end gap-2 pt-2 border-t border-slate-100">
          <button @click="showAddTrustedModal = false" class="np-btn-secondary">Cancel</button>
          <button @click="saveTrusted" :disabled="busy === 'save_trusted'" class="np-btn-primary">
            {{ busy === 'save_trusted' ? 'Saving...' : 'Add Address' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import {
  Download,
  Plus,
  RefreshCw,
  Search,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  Upload,
  X,
} from 'lucide-vue-next'
import { useAuthStore } from '~/stores/auth'

type Section = 'overview' | 'firewall' | 'ssh' | 'trusted' | 'events' | 'audit' | 'account'

const { apiFetch } = useApi()
const auth = useAuthStore()

const activeSection = ref<Section>('overview')
const busy = ref('')
const error = ref('')

const overview = ref<any>(null)
const fwStatus = ref<any>({ active: false, icmp_blocked: false })
const rules = ref<any[]>([])
const selectedRuleIds = ref<number[]>([])
const rulesSearch = ref('')
const rulesActionFilter = ref('all')
const sshSettings = ref<any>({})
const sshLogs = ref<any>(null)
const trustedIps = ref<any[]>([])
const panelLogins = ref<any[]>([])
const auditLogs = ref<any[]>([])
const auditSearch = ref('')

const showRuleModal = ref(false)
const editingRuleId = ref<number | null>(null)
const ruleForm = reactive({ port: '', protocol: 'tcp', action: 'allow', source_ip: 'any', comment: '' })

const showAddTrustedModal = ref(false)
const trustedForm = reactive({ ip: '', label: '', comment: '' })

const totpSetup = ref<any>(null)
const totpCode = ref('')
const recoveryCodes = ref<string[]>([])

const importInput = ref<HTMLInputElement | null>(null)

const navSections = [
  { key: 'overview' as Section, label: 'Overview', icon: ShieldAlert },
  { key: 'firewall' as Section, label: 'Firewall', icon: ShieldCheck },
  { key: 'ssh' as Section, label: 'SSH Protection', icon: ShieldAlert },
  { key: 'trusted' as Section, label: 'Trusted Addresses', icon: ShieldCheck },
  { key: 'events' as Section, label: 'Security Events', icon: ShieldAlert },
  { key: 'audit' as Section, label: 'Audit Trail', icon: ShieldCheck },
  { key: 'account' as Section, label: 'Account Security', icon: ShieldCheck },
]

const sectionTitle = computed(() => {
  const found = navSections.find((s) => s.key === activeSection.value)
  return found ? found.label : 'Security'
})

const sectionSubtitle = computed(() => {
  switch (activeSection.value) {
    case 'overview':
      return 'Monitor your server security posture and respond to threats before they impact your services.'
    case 'firewall':
      return 'Manage host firewall rules, ICMP filtering and the complete rule table.'
    case 'ssh':
      return 'Harden the SSH daemon and review every authentication attempt.'
    case 'trusted':
      return 'Addresses that intrusion protection must never block.'
    case 'events':
      return 'Panel and SSH authentication history.'
    case 'audit':
      return 'Immutable record of every privileged action performed in the panel.'
    case 'account':
      return 'Two-factor authentication for your panel account.'
    default:
      return ''
  }
})

const protectionCount = computed(() => overview.value?.protections?.length ?? 0)
const healthyCount = computed(() => (overview.value?.protections || []).filter((p: any) => p.healthy).length)

const filteredRules = computed(() => {
  const q = rulesSearch.value.trim().toLowerCase()
  return rules.value.filter((r) => {
    if (rulesActionFilter.value !== 'all' && r.action !== rulesActionFilter.value) return false
    if (!q) return true
    return (
      String(r.port).includes(q) ||
      String(r.source_ip).toLowerCase().includes(q) ||
      String(r.comment || '').toLowerCase().includes(q) ||
      String(r.protocol).toLowerCase().includes(q)
    )
  })
})

const ipRuleCount = computed(() => rules.value.filter((r) => r.source_ip && r.source_ip !== 'any').length)

const liveRuleMutationsAvailable = computed(() => {
  return ['live_ufw', 'mock'].includes(fwStatus.value.rule_source)
})

const liveRuleSourceWarning = computed(() => {
  const source = fwStatus.value.rule_source
  if (source === 'inactive') {
    return 'UFW is inactive. The table shows the last known rule mirror; live rule mutations are disabled until UFW is active.'
  }
  if (source === 'unsupported') {
    return 'The complete live UFW rule listing is unsupported. The table shows the last known rule mirror and live rule mutations are disabled.'
  }
  if (source === 'unavailable') {
    return 'Live UFW state is unavailable. The table shows the last known rule mirror and live rule mutations are disabled.'
  }
  return ''
})

const filteredAuditLogs = computed(() => {
  const q = auditSearch.value.trim().toLowerCase()
  if (!q) return auditLogs.value
  return auditLogs.value.filter((l) =>
    [l.action, l.actor_username, l.target_resource, l.source_ip, l.permission]
      .filter(Boolean)
      .some((v: string) => String(v).toLowerCase().includes(q)),
  )
})
const allSelected = computed(
  () => filteredRules.value.length > 0 && filteredRules.value.every((r) => selectedRuleIds.value.includes(r.id)),
)

const sshForm = reactive({
  port: 22,
  password_authentication: true,
  pubkey_authentication: true,
  permit_root_login: 'prohibit-password',
  max_auth_tries: 6,
  acknowledge_lockout_risk: false,
})

function formatDate(iso?: string | null) {
  if (!iso) return '—'
  try {
    return new Date(iso).toLocaleString()
  } catch {
    return iso
  }
}

function isTrusted(ip: string) {
  return trustedIps.value.some((t) => t.ip === ip)
}

function notify(msg: string) {
  error.value = ''
  const el = document.getElementById('np-toast')
  if (el) {
    el.textContent = msg
    el.classList.remove('hidden')
    setTimeout(() => el.classList.add('hidden'), 3500)
  }
}

function fail(e: any) {
  error.value = e?.message || String(e)
}

async function load() {
  busy.value = 'load'
  error.value = ''
  try {
    const [ov, fw, rl, ssh, logs, trusted, logins] = await Promise.all([
      apiFetch<any>('/security/overview'),
      apiFetch<any>('/firewall/status'),
      apiFetch<any[]>('/firewall/rules'),
      apiFetch<any>('/security/ssh/settings'),
      apiFetch<any>('/security/ssh/logs?lines=500'),
      apiFetch<any[]>('/security/trusted-ips'),
      apiFetch<any[]>('/security/logins?limit=100'),
    ])
    overview.value = ov
    fwStatus.value = fw
    rules.value = rl
    sshSettings.value = ssh
    sshLogs.value = logs
    trustedIps.value = trusted
    panelLogins.value = logins
    applySshForm(ssh)
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

function applySshForm(s: any) {
  sshForm.port = s?.port ?? 22
  sshForm.password_authentication = !!s?.password_authentication
  sshForm.pubkey_authentication = !!s?.pubkey_authentication
  sshForm.permit_root_login = s?.permit_root_login ?? 'prohibit-password'
  sshForm.max_auth_tries = s?.max_auth_tries ?? 6
  sshForm.acknowledge_lockout_risk = false
}

async function loadSsh() {
  try {
    const s = await apiFetch<any>('/security/ssh/settings')
    sshSettings.value = s
    applySshForm(s)
    notify('SSH settings reloaded')
  } catch (e: any) {
    fail(e)
  }
}

async function saveSsh() {
  busy.value = 'save_ssh'
  try {
    await apiFetch('/security/ssh/settings', {
      method: 'PUT',
      body: {
        port: sshForm.port,
        password_authentication: sshForm.password_authentication,
        pubkey_authentication: sshForm.pubkey_authentication,
        permit_root_login: sshForm.permit_root_login,
        max_auth_tries: sshForm.max_auth_tries,
        acknowledge_lockout_risk: sshForm.acknowledge_lockout_risk,
      },
    })
    notify('SSH settings applied and the service reloaded')
    await load()
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function toggleUfw(enable: boolean) {
  busy.value = 'toggle_ufw'
  try {
    await apiFetch(`/firewall/toggle?enable=${enable}`, { method: 'POST' })
    notify(enable ? 'Firewall enabled' : 'Firewall disabled')
    await load()
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function toggleIcmp(enabled: boolean) {
  busy.value = 'toggle_icmp'
  try {
    await apiFetch('/firewall/icmp', { method: 'POST', body: { enabled } })
    notify(enabled ? 'ICMP traffic is now blocked' : 'ICMP traffic is now allowed')
    await load()
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

function openRuleModal(rule?: any) {
  editingRuleId.value = rule?.id ?? null
  ruleForm.port = rule?.port ?? ''
  ruleForm.protocol = rule?.protocol ?? 'tcp'
  ruleForm.action = rule?.action ?? 'allow'
  ruleForm.source_ip = rule?.source_ip ?? 'any'
  ruleForm.comment = rule?.comment ?? ''
  showRuleModal.value = true
}

async function saveRule() {
  busy.value = 'save_rule'
  try {
    if (editingRuleId.value) {
      await apiFetch(`/firewall/rules/${editingRuleId.value}`, { method: 'PUT', body: { ...ruleForm } })
      notify('Firewall rule updated')
    } else {
      await apiFetch('/firewall/rules', { method: 'POST', body: { ...ruleForm } })
      notify(`Rule for port ${ruleForm.port} created`)
    }
    showRuleModal.value = false
    selectedRuleIds.value = []
    await load()
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function deleteRule(id: number) {
  if (!window.confirm('Delete this firewall rule?')) return
  try {
    await apiFetch(`/firewall/rules/${id}`, { method: 'DELETE' })
    notify('Firewall rule deleted')
    selectedRuleIds.value = selectedRuleIds.value.filter((x) => x !== id)
    await load()
  } catch (e: any) {
    fail(e)
  }
}

async function batchDelete() {
  if (!window.confirm(`Delete ${selectedRuleIds.value.length} selected rule(s)?`)) return
  try {
    const res = await apiFetch<any>('/firewall/rules/batch-delete', {
      method: 'POST',
      body: { ids: selectedRuleIds.value },
    })
    notify(`Deleted ${res?.deleted ?? selectedRuleIds.value.length} rule(s)`)
    selectedRuleIds.value = []
    await load()
  } catch (e: any) {
    fail(e)
  }
}

function toggleAll() {
  if (allSelected.value) {
    selectedRuleIds.value = selectedRuleIds.value.filter(
      (id) => !filteredRules.value.some((r) => r.id === id),
    )
  } else {
    const ids = filteredRules.value.map((r) => r.id)
    selectedRuleIds.value = Array.from(new Set([...selectedRuleIds.value, ...ids]))
  }
}

async function exportRules() {
  try {
    const payload = await apiFetch<any>('/firewall/rules/export')
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `nexopanel-firewall-rules-${new Date().toISOString().slice(0, 10)}.json`
    a.click()
    URL.revokeObjectURL(url)
    notify('Rules exported')
  } catch (e: any) {
    fail(e)
  }
}

async function importRules(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  try {
    const text = await file.text()
    const parsed = JSON.parse(text)
    const res = await apiFetch<any>('/firewall/rules/import', { method: 'POST', body: parsed })
    notify(`Imported ${res?.imported ?? 0} rule(s), skipped ${res?.skipped ?? 0}`)
    await load()
  } catch (e: any) {
    fail(e)
  } finally {
    input.value = ''
  }
}

async function saveTrusted() {
  busy.value = 'save_trusted'
  try {
    await apiFetch('/security/trusted-ips', { method: 'POST', body: { ...trustedForm } })
    showAddTrustedModal.value = false
    trustedForm.ip = ''
    trustedForm.label = ''
    trustedForm.comment = ''
    notify('Trusted address added')
    await load()
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function removeTrusted(id: number) {
  if (!window.confirm('Remove this trusted address?')) return
  try {
    await apiFetch(`/security/trusted-ips/${id}`, { method: 'DELETE' })
    notify('Trusted address removed')
    await load()
  } catch (e: any) {
    fail(e)
  }
}

async function trustIp(ip: string, label = '') {
  try {
    await apiFetch('/security/trusted-ips', { method: 'POST', body: { ip, label, comment: 'Added from attack sources' } })
    notify(`${ip} is now trusted`)
    await load()
  } catch (e: any) {
    fail(e)
  }
}

async function applyTrusted() {
  busy.value = 'apply_trusted'
  try {
    const res = await apiFetch<any>('/security/trusted-ips/apply', { method: 'POST' })
    notify(res?.message || 'Trusted list applied')
    await load()
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function banIp(ip: string) {
  try {
    await apiFetch('/firewall/fail2ban/ban', { method: 'POST', body: { jail: 'sshd', ip } })
    notify(`${ip} banned`)
    await load()
  } catch (e: any) {
    fail(e)
  }
}

function switchSection(key: Section) {
  activeSection.value = key
  if (key === 'audit') loadAudit()
}

async function loadAudit() {
  try {
    auditLogs.value = await apiFetch<any[]>('/system/audit-logs?limit=200')
  } catch (e: any) {
    fail(e)
  }
}

async function start2fa() {
  try {
    totpSetup.value = await apiFetch<any>('/auth/2fa/setup', { method: 'POST' })
  } catch (e: any) {
    fail(e)
  }
}

async function confirm2fa() {
  try {
    const res = await apiFetch<any>('/auth/2fa/enable', {
      method: 'POST',
      body: { secret: totpSetup.value.secret, code: totpCode.value },
    })
    recoveryCodes.value = res.recovery_codes || []
    totpSetup.value = null
    totpCode.value = ''
    if (auth.user) auth.user.totp_enabled = true
    notify('Two-factor authentication enabled')
  } catch (e: any) {
    fail(e)
  }
}

async function disable2fa() {
  if (!window.confirm('Disable two-factor authentication for your account?')) return
  try {
    await apiFetch('/auth/2fa/disable', { method: 'POST' })
    if (auth.user) auth.user.totp_enabled = false
    notify('Two-factor authentication disabled')
  } catch (e: any) {
    fail(e)
  }
}

onMounted(load)
</script>
