<template>
  <div class="space-y-4">
    <header class="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h1 class="text-base font-bold text-slate-900 flex items-center gap-2">
          <Rocket class="w-4.5 h-4.5 text-emerald-600" />
          Automated Deployments
        </h1>
        <p class="text-xs text-slate-500 mt-1">
          Detect application settings, review the deployment plan, approve it, and follow the live deployment log.
        </p>
      </div>
      <div class="flex items-center gap-2">
        <button
          v-if="canRead"
          class="np-btn-secondary"
          :disabled="isLoading"
          @click="refreshDeployments"
        >
          <RefreshCw :class="isLoading ? 'animate-spin' : ''" class="w-3.5 h-3.5" />
          <span>Refresh</span>
        </button>
        <button v-if="canRead" class="np-btn-secondary" @click="openCredentialManager">
          <KeyRound class="w-3.5 h-3.5" />
          <span>Credentials</span>
        </button>
        <button v-if="canWrite" class="np-btn-primary" @click="openNewDeployment">
          <Plus class="w-3.5 h-3.5" />
          <span>New Deployment</span>
        </button>
      </div>
    </header>

    <div v-if="!canRead" class="np-card p-8 text-center">
      <ShieldCheck class="w-8 h-8 mx-auto text-slate-400 mb-2" />
      <h2 class="text-sm font-semibold text-slate-800">Deployment access is required</h2>
      <p class="text-xs text-slate-500 mt-1">Your account does not have the <code>deployments:read</code> permission.</p>
    </div>

    <template v-else>
      <div
        v-if="globalError"
        class="rounded-md border border-rose-200 bg-rose-50 px-3 py-2.5 flex items-start justify-between gap-3 text-xs text-rose-800"
      >
        <div class="flex items-start gap-2">
          <AlertCircle class="w-4 h-4 text-rose-600 shrink-0 mt-px" />
          <span>{{ globalError }}</span>
        </div>
        <button class="text-rose-600 hover:text-rose-900" title="Dismiss error" @click="globalError = ''">
          <X class="w-3.5 h-3.5" />
        </button>
      </div>

      <div
        v-if="notice"
        class="rounded-md border border-emerald-200 bg-emerald-50 px-3 py-2.5 flex items-start justify-between gap-3 text-xs text-emerald-800"
      >
        <div class="flex items-start gap-2">
          <CheckCircle2 class="w-4 h-4 text-emerald-600 shrink-0 mt-px" />
          <span>{{ notice }}</span>
        </div>
        <button class="text-emerald-600 hover:text-emerald-900" title="Dismiss notice" @click="notice = ''">
          <X class="w-3.5 h-3.5" />
        </button>
      </div>

      <div class="np-card p-2.5 flex flex-wrap items-center justify-between gap-2">
        <div class="relative w-full sm:w-72">
          <FileText class="w-3.5 h-3.5 absolute left-2.5 top-2.5 text-slate-400" />
          <input
            v-model="search"
            type="search"
            placeholder="Search name, domain, source, or status…"
            class="np-input pl-8"
          />
        </div>
        <div class="flex items-center gap-3 text-[11px] text-slate-500">
          <span>{{ filteredDeployments.length }} of {{ deployments.length }} deployments</span>
          <span v-if="lastLoadedAt" class="hidden sm:inline">Updated {{ formatTime(lastLoadedAt) }}</span>
        </div>
      </div>

      <div class="np-card overflow-hidden">
        <div class="px-4 py-2.5 border-b border-slate-200 flex items-center justify-between">
          <h2 class="font-semibold text-xs">Deployment History</h2>
          <span class="text-[10px] text-slate-400">Newest deployments first</span>
        </div>
        <div class="overflow-x-auto">
          <table class="np-table">
            <thead>
              <tr>
                <th>Application</th>
                <th>Published under</th>
                <th>Source</th>
                <th>Runtime</th>
                <th>Status</th>
                <th>Created</th>
                <th class="text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="isLoading" class="hover:bg-slate-50/80">
                <td colspan="7" class="text-center text-slate-400 py-10">
                  <Loader2 class="w-4 h-4 animate-spin mx-auto mb-2" />
                  Loading deployment history…
                </td>
              </tr>
              <tr v-else-if="!filteredDeployments.length" class="hover:bg-slate-50/80">
                <td colspan="7" class="text-center text-slate-400 py-10">
                  <Rocket class="w-6 h-6 mx-auto mb-2 text-slate-300" />
                  <p>{{ deployments.length ? 'No deployments match your search.' : 'No deployments have been created yet.' }}</p>
                  <button v-if="canWrite && !deployments.length" class="text-emerald-600 hover:underline mt-1" @click="openNewDeployment">
                    Create the first deployment
                  </button>
                </td>
              </tr>
              <template v-else>
                <tr v-for="deployment in filteredDeployments" :key="deployment.id" class="hover:bg-slate-50/80">
                  <td>
                    <div class="font-semibold text-slate-800">{{ deployment.name || `Deployment ${deployment.id}` }}</div>
                    <div class="text-[10px] text-slate-400 font-mono mt-0.5">#{{ deployment.id }}</div>
                  </td>
                  <td class="font-medium text-slate-700">
                    <div class="font-mono text-[11px]">{{ deploymentRoute(deployment) || '—' }}</div>
                    <div v-if="deploymentRouteKind(deployment) !== 'domain'" class="text-[10px] text-slate-400 mt-0.5">
                      {{ deploymentRouteKind(deployment) === 'ip_port' ? 'server address and port' : 'domain name and port' }}
                    </div>
                  </td>
                  <td>
                    <span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded border bg-slate-50 text-slate-600 border-slate-200 font-medium">
                      <GitBranch v-if="sourceType(deployment) === 'git'" class="w-3 h-3" />
                      <Archive v-else class="w-3 h-3" />
                      {{ sourceLabel(deployment) }}
                    </span>
                  </td>
                  <td class="uppercase font-mono text-[11px]">{{ deploymentRuntime(deployment) }}</td>
                  <td>
                    <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded border text-[10px] font-semibold" :class="statusClass(deploymentStatus(deployment))">
                      <span class="w-1.5 h-1.5 rounded-full" :class="statusDotClass(deploymentStatus(deployment))" />
                      {{ statusLabel(deploymentStatus(deployment)) }}
                    </span>
                  </td>
                  <td class="text-[11px] text-slate-500 whitespace-nowrap">{{ formatTime(deployment.created_at) }}</td>
                  <td class="text-right whitespace-nowrap">
                    <button
                      v-if="canRead"
                      class="text-emerald-600 hover:underline font-medium mr-3"
                      :disabled="openingDetailId === deployment.id"
                      @click="openReview(deployment)"
                    >
                      {{ openingDetailId === deployment.id ? 'Loading…' : 'Review' }}
                    </button>
                    <button
                      v-if="canRead"
                      class="text-blue-600 hover:underline mr-3"
                      @click="openHistoricalLogs(deployment)"
                    >
                      Logs
                    </button>
                    <button
                      v-if="canRead && canBrowseFiles"
                      class="text-amber-600 hover:underline mr-3"
                      :disabled="openingSourceId === deployment.id"
                      title="Show the source files of the application in the file manager"
                      @click="openSourceFiles(deployment)"
                    >
                      {{ openingSourceId === deployment.id ? 'Opening…' : 'Files' }}
                    </button>
                    <button
                      v-if="canWrite && canDeployStatus(deploymentStatus(deployment)) && approvedPlanHashFor(deployment)"
                      class="text-indigo-600 hover:underline mr-3"
                      @click="deployDeployment(deployment)"
                    >
                      Deploy
                    </button>
                    <button
                      v-if="canDelete && deploymentStatus(deployment) !== 'deploying'"
                      class="text-rose-600 hover:underline"
                      @click="deleteDeployment(deployment)"
                    >
                      Delete
                    </button>
                    <span v-if="!canWrite && !canDelete" class="text-slate-300">—</span>
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
        </div>
      </div>
    </template>

    <!-- New Deployment Modal -->
    <div v-if="showNewModal" class="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4" @click.self="closeNewDeployment">
      <div class="bg-white rounded-lg shadow-2xl w-full max-w-3xl max-h-[90vh] flex flex-col overflow-hidden">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between bg-slate-50">
          <div>
            <h2 class="text-sm font-bold text-slate-800">{{ credentialManagerOnly ? 'Repository Credentials' : 'New Deployment' }}</h2>
            <p class="text-[10px] text-slate-500 mt-0.5">
              {{ credentialManagerOnly ? 'List, rotate, and remove repository credentials according to your permissions.' : 'Upload an archive or connect a Git repository for automatic detection.' }}
            </p>
          </div>
          <button class="np-btn-secondary" :disabled="isCreating" @click="closeNewDeployment">Close</button>
        </div>

        <div v-if="!credentialManagerOnly" class="border-b border-slate-200 px-5">
          <div class="flex gap-5">
            <button
              class="px-1 py-2.5 text-xs font-semibold border-b-2 transition-colors"
              :class="newDeploymentTab === 'archive' ? 'border-emerald-600 text-emerald-700' : 'border-transparent text-slate-500 hover:text-slate-800'"
              @click="newDeploymentTab = 'archive'"
            >
              <Archive class="w-3.5 h-3.5 inline mr-1.5" />
              Archive
            </button>
            <button
              class="px-1 py-2.5 text-xs font-semibold border-b-2 transition-colors"
              :class="newDeploymentTab === 'git' ? 'border-emerald-600 text-emerald-700' : 'border-transparent text-slate-500 hover:text-slate-800'"
              @click="newDeploymentTab = 'git'"
            >
              <GitBranch class="w-3.5 h-3.5 inline mr-1.5" />
              Git
            </button>
          </div>
        </div>

        <div class="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
          <div
            v-if="newDeploymentError"
            class="rounded border border-rose-200 bg-rose-50 px-3 py-2 text-rose-800"
          >
            {{ newDeploymentError }}
          </div>

          <div v-if="newDeploymentTab === 'archive'" class="space-y-4">
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Application name</label>
                <input v-model.trim="archiveForm.name" class="np-input" placeholder="My application" />
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Published under</label>
                <select v-model="archiveForm.route_kind" class="np-input">
                  <option value="domain">Domain name</option>
                  <option value="domain_port">Domain name and port</option>
                  <option value="ip_port">Server address and port</option>
                </select>
              </div>
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">
                  {{ archiveForm.route_kind === 'ip_port' ? 'Server address' : 'Domain' }}
                </label>
                <input
                  v-model.trim="archiveForm.domain"
                  class="np-input font-mono"
                  :placeholder="archiveForm.route_kind === 'ip_port' ? '203.0.113.10' : 'app.example.com'"
                />
                <p class="text-[10px] text-slate-500 mt-1">
                  {{ archiveForm.route_kind === 'ip_port'
                    ? 'The application is served on this address of the node, on the port below.'
                    : archiveForm.route_kind === 'domain_port'
                      ? 'The application is served under this name, on the port below.'
                      : 'The application is served on the standard HTTP ports under this name.' }}
                </p>
              </div>
              <div v-if="archiveForm.route_kind !== 'domain'">
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Port</label>
                <input v-model.number="archiveForm.bind_port" type="number" min="1024" max="65535" class="np-input font-mono" placeholder="8080" />
                <p class="text-[10px] text-slate-500 mt-1">Every application may run on a port of its own.</p>
              </div>
            </div>
            <div>
              <label class="block text-[11px] font-semibold text-slate-600 mb-1">Application archive</label>
              <label class="border border-dashed border-slate-300 rounded-lg bg-slate-50 hover:bg-slate-100 transition-colors p-5 flex flex-col items-center justify-center text-center cursor-pointer">
                <Upload class="w-6 h-6 text-emerald-600 mb-2" />
                <span class="font-semibold text-slate-700">{{ archiveFile?.name || 'Choose an archive file' }}</span>
                <span class="text-[10px] text-slate-500 mt-1">ZIP, TAR, or TGZ archive containing the application source.</span>
                <input type="file" class="hidden" accept=".zip,.tar,.tgz,.tar.gz,application/zip,application/x-tar,application/gzip" @change="onArchiveSelected" />
              </label>
            </div>
          </div>

          <div v-else class="space-y-4">
            <template v-if="!credentialManagerOnly">
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Application name</label>
                <input v-model.trim="gitForm.name" class="np-input" placeholder="My application" />
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Published under</label>
                <select v-model="gitForm.route_kind" class="np-input">
                  <option value="domain">Domain name</option>
                  <option value="domain_port">Domain name and port</option>
                  <option value="ip_port">Server address and port</option>
                </select>
              </div>
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">
                  {{ gitForm.route_kind === 'ip_port' ? 'Server address' : 'Domain' }}
                </label>
                <input
                  v-model.trim="gitForm.domain"
                  class="np-input font-mono"
                  :placeholder="gitForm.route_kind === 'ip_port' ? '203.0.113.10' : 'app.example.com'"
                />
                <p class="text-[10px] text-slate-500 mt-1">
                  {{ gitForm.route_kind === 'ip_port'
                    ? 'The application is served on this address of the node, on the port below.'
                    : gitForm.route_kind === 'domain_port'
                      ? 'The application is served under this name, on the port below.'
                      : 'The application is served on the standard HTTP ports under this name.' }}
                </p>
              </div>
              <div v-if="gitForm.route_kind !== 'domain'">
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Port</label>
                <input v-model.number="gitForm.bind_port" type="number" min="1024" max="65535" class="np-input font-mono" placeholder="8080" />
                <p class="text-[10px] text-slate-500 mt-1">Every application may run on a port of its own.</p>
              </div>
            </div>
            <div>
              <label class="block text-[11px] font-semibold text-slate-600 mb-1">Repository URL</label>
              <input v-model.trim="gitForm.repository_url" class="np-input font-mono" placeholder="https://github.com/example/project.git" />
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Branch (optional)</label>
                <input v-model.trim="gitForm.branch" class="np-input font-mono" placeholder="main" />
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Git credential (optional)</label>
                <select v-model="gitForm.credential_id" class="np-input">
                  <option :value="null">No credential (public repository)</option>
                  <option v-for="credential in credentials" :key="credential.id" :value="credential.id">
                    {{ credential.name }} · {{ credential.kind.toUpperCase() }}
                  </option>
                </select>
              </div>
            </div>
            </template>

            <div class="rounded-lg border border-slate-200 bg-slate-50/60 overflow-hidden">
              <div class="px-3 py-2 border-b border-slate-200 flex items-center justify-between">
                <div class="flex items-center gap-2 font-semibold text-slate-700">
                  <KeyRound class="w-3.5 h-3.5 text-emerald-600" />
                  Repository credentials
                </div>
                <button
                  v-if="canWrite"
                  class="text-emerald-600 hover:underline font-medium"
                  @click="toggleCredentialForm"
                >
                  {{ showCredentialForm ? 'Cancel' : '+ Add credential' }}
                </button>
              </div>

              <div
                v-if="credentialError && !showCredentialForm"
                class="mx-3 my-3 rounded border border-rose-200 bg-rose-50 px-2.5 py-2 text-rose-800"
              >
                {{ credentialError }}
              </div>

              <div v-if="credentialsLoading" class="px-3 py-4 text-center text-slate-400">
                <Loader2 class="w-3.5 h-3.5 animate-spin mx-auto mb-1" />
                Loading credentials…
              </div>
              <div v-else-if="!credentials.length" class="px-3 py-4 text-center text-slate-400">
                No repository credentials have been created.
              </div>
              <div v-else class="divide-y divide-slate-200 bg-white">
                <div v-for="credential in credentials" :key="credential.id" class="px-3 py-2.5 flex items-center gap-3">
                  <div class="min-w-0 flex-1">
                    <div class="flex items-center gap-2">
                      <span class="font-semibold text-slate-700 truncate">{{ credential.name }}</span>
                      <span class="px-1.5 py-0.5 rounded bg-slate-100 text-[9px] font-semibold text-slate-600">{{ credential.kind.toUpperCase() }}</span>
                    </div>
                    <div class="text-[10px] text-slate-400 font-mono truncate mt-0.5">
                      {{ credential.scope }}<template v-if="credential.fingerprint"> · {{ credential.fingerprint }}</template>
                    </div>
                  </div>
                  <button
                    v-if="canWrite"
                    class="text-indigo-600 hover:underline mr-3"
                    :disabled="credentialBusyId === credential.id"
                    @click="rotateCredential(credential)"
                  >
                    Rotate
                  </button>
                  <button
                    v-if="canDelete"
                    class="text-rose-600 hover:underline"
                    :disabled="credentialBusyId === credential.id"
                    @click="deleteCredential(credential)"
                  >
                    {{ credentialBusyId === credential.id ? 'Deleting…' : 'Delete' }}
                  </button>
                </div>
              </div>

              <div v-if="showCredentialForm" class="border-t border-slate-200 bg-white p-3 space-y-3">
                <div
                  v-if="credentialError"
                  class="rounded border border-rose-200 bg-rose-50 px-2.5 py-2 text-rose-800"
                >
                  {{ credentialError }}
                </div>
                <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
                  <div>
                    <label class="block text-[10px] font-semibold text-slate-600 mb-1">Name</label>
                    <input v-model.trim="credentialDraft.name" class="np-input" placeholder="GitHub deploy key" />
                  </div>
                  <div>
                    <label class="block text-[10px] font-semibold text-slate-600 mb-1">Type</label>
                    <select v-model="credentialDraft.kind" class="np-input" :disabled="Boolean(editingCredentialId)">
                      <option value="pat">Personal access token</option>
                      <option value="ssh_key">SSH key</option>
                    </select>
                  </div>
                  <div>
                    <label class="block text-[10px] font-semibold text-slate-600 mb-1">Scope</label>
                    <input v-model.trim="credentialDraft.scope" class="np-input" placeholder="repository" />
                  </div>
                </div>
                <div v-if="credentialDraft.kind === 'pat'">
                  <label class="block text-[10px] font-semibold text-slate-600 mb-1">Token</label>
                  <input v-model="credentialDraft.secret" type="password" class="np-input font-mono" autocomplete="new-password" placeholder="ghp_…" />
                </div>
                <div v-else class="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <div class="sm:col-span-2">
                    <label class="block text-[10px] font-semibold text-slate-600 mb-1">Private key</label>
                    <textarea v-model="credentialDraft.private_key" rows="4" class="np-input font-mono" placeholder="-----BEGIN OPENSSH PRIVATE KEY-----" />
                  </div>
                  <div class="sm:col-span-2">
                    <label class="block text-[10px] font-semibold text-slate-600 mb-1">
                      Known hosts {{ editingCredentialId ? '(optional; leave blank to keep the current entry)' : '(required)' }}
                    </label>
                    <textarea v-model="credentialDraft.known_hosts" rows="3" class="np-input font-mono" placeholder="github.com ssh-ed25519 AAAA…" />
                    <p class="text-[9px] text-slate-400 mt-1">Pin the repository host key to prevent SSH host-key spoofing.</p>
                  </div>
                </div>
                <div class="flex justify-end">
                  <button v-if="canWrite" class="np-btn-primary" :disabled="credentialSaving" @click="editingCredentialId ? rotateCredential() : createCredential()">
                    <Loader2 v-if="credentialSaving" class="w-3.5 h-3.5 animate-spin" />
                    <RefreshCw v-else class="w-3.5 h-3.5" />
                    <span>{{ credentialSaving ? 'Saving…' : (editingCredentialId ? 'Rotate credential' : 'Save credential') }}</span>
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div class="px-5 py-3 border-t border-slate-200 flex justify-end gap-2 bg-slate-50">
          <button class="np-btn-secondary" :disabled="isCreating" @click="closeNewDeployment">
            {{ credentialManagerOnly ? 'Close' : 'Cancel' }}
          </button>
          <button
            v-if="!credentialManagerOnly"
            class="np-btn-primary"
            :disabled="isCreating"
            @click="newDeploymentTab === 'archive' ? createArchiveDeployment() : createGitDeployment()"
          >
            <Loader2 v-if="isCreating" class="w-3.5 h-3.5 animate-spin" />
            <Rocket v-else class="w-3.5 h-3.5" />
            <span>{{ isCreating ? 'Detecting…' : 'Create & Detect' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Detection Review / Approval Modal -->
    <div v-if="showReviewModal" class="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4" @click.self="closeReviewModal">
      <div class="bg-white rounded-lg shadow-2xl w-full max-w-5xl max-h-[92vh] flex flex-col overflow-hidden">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between bg-slate-50 gap-3">
          <div class="min-w-0">
            <div class="flex items-center gap-2">
              <h2 class="text-sm font-bold text-slate-800 truncate">Review Deployment</h2>
              <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded border text-[10px] font-semibold" :class="statusClass(deploymentStatus(reviewDetail))">
                <span class="w-1.5 h-1.5 rounded-full" :class="statusDotClass(deploymentStatus(reviewDetail))" />
                {{ statusLabel(deploymentStatus(reviewDetail)) }}
              </span>
            </div>
            <p class="text-[10px] text-slate-500 mt-0.5 truncate">
              {{ reviewDetail?.name || 'Detected application' }} · {{ deploymentRoute(reviewDetail) || 'No route' }}
              <template v-if="deploymentRouteKind(reviewDetail) !== 'domain'">
                · {{ deploymentRouteKind(reviewDetail) === 'ip_port' ? 'server address and port' : 'domain name and port' }}
              </template>
              <template v-if="planHash"> · Plan <code class="font-mono">{{ shortHash(planHash) }}</code></template>
            </p>
            <a
              v-if="deploymentUrl(reviewDetail)"
              :href="deploymentUrl(reviewDetail)"
              target="_blank"
              rel="noopener noreferrer"
              class="inline-flex items-center gap-1 mt-1 text-[10px] font-semibold text-emerald-700 hover:text-emerald-800"
            >
              <ExternalLink class="w-3 h-3" />
              <span>Open {{ deploymentUrl(reviewDetail) }}</span>
            </a>
          </div>
          <button class="np-btn-secondary" :disabled="isDeploying" @click="closeReviewModal">Close</button>
        </div>

        <div class="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
          <div
            v-if="reviewError"
            class="rounded border border-rose-200 bg-rose-50 px-3 py-2 text-rose-800 flex items-start justify-between gap-2"
          >
            <span>{{ reviewError }}</span>
            <button class="text-rose-600" @click="reviewError = ''"><X class="w-3.5 h-3.5" /></button>
          </div>

          <div
            v-if="reviewDetail?.error"
            class="rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-rose-800"
          >
            <span class="font-semibold">Deployment error:</span> {{ reviewDetail.error }}
          </div>

          <div class="rounded-md border border-blue-200 bg-blue-50 px-3 py-2 text-blue-800">
            <template v-if="deploymentStatus(reviewDetail) === 'review'">
              The runtime was detected automatically. Review every setting before approving the deployment plan.
            </template>
            <template v-else>
              This deployment is already published. Review the settings of the release - editing the plan returns the
              deployment to review, so the plan is approved again before the next release.
            </template>
          </div>

          <section class="rounded-md border border-slate-200 bg-white p-3 space-y-3">
            <div class="flex items-start justify-between gap-3">
              <div>
                <h3 class="text-xs font-bold text-slate-800">Route</h3>
                <p class="text-[10px] text-slate-500 mt-0.5">
                  Where the application is published. A new route returns the deployment to the review state, so the
                  plan is approved again before the release is published under it.
                </p>
              </div>
              <button
                v-if="!editingRoute"
                class="np-btn-secondary"
                :disabled="!canEditPlan"
                @click="startRouteEdit"
              >
                <Pencil class="w-3.5 h-3.5" />
                <span>Change route</span>
              </button>
            </div>
            <div class="flex flex-wrap items-center gap-2 text-[11px]">
              <Globe class="w-3.5 h-3.5 text-slate-400" />
              <span class="font-mono text-slate-700">{{ deploymentRoute(reviewDetail) || 'No route' }}</span>
              <span class="text-slate-400">{{ routeKindLabel(deploymentRouteKind(reviewDetail)) }}</span>
            </div>
            <div v-if="editingRoute" class="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Route type</label>
                <select v-model="routeForm.route_kind" class="np-input">
                  <option value="domain">Domain name</option>
                  <option value="domain_port">Domain name and port</option>
                  <option value="ip_port">Server address and port</option>
                </select>
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Domain name or server address</label>
                <input
                  v-model.trim="routeForm.domain"
                  class="np-input font-mono"
                  :placeholder="routeForm.route_kind === 'ip_port' ? '203.0.113.10' : 'app.example.com'"
                />
              </div>
              <div v-if="routeForm.route_kind !== 'domain'">
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Port</label>
                <input
                  v-model.number="routeForm.bind_port"
                  type="number"
                  min="1024"
                  max="65535"
                  class="np-input font-mono"
                  placeholder="8080"
                />
              </div>
              <div class="sm:col-span-3 flex items-center justify-end gap-2">
                <button class="np-btn-secondary" :disabled="savingRoute" @click="editingRoute = false">Cancel</button>
                <button class="np-btn-primary" :disabled="savingRoute" @click="saveRoute">
                  <Loader2 v-if="savingRoute" class="w-3.5 h-3.5 animate-spin" />
                  <span>Save route</span>
                </button>
              </div>
            </div>
          </section>

          <section
            v-if="detectionConfidence !== null || detectionWarnings.length || detectionEvidence.length || detectedFiles.length || detectionAlternatives.length"
            class="rounded-md border border-slate-200 bg-slate-50/70 p-3 space-y-3"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h3 class="text-xs font-bold text-slate-800">Detection evidence</h3>
              <span
                v-if="detectionConfidence !== null"
                class="rounded border border-slate-200 bg-white px-2 py-0.5 text-[10px] font-semibold text-slate-600"
              >
                Confidence {{ formatConfidence(detectionConfidence) }}
              </span>
            </div>

            <div v-if="detectionWarnings.length">
              <div class="font-semibold text-amber-800 mb-1">Detection warnings</div>
              <ul class="list-disc pl-4 space-y-0.5 text-amber-800">
                <li v-for="warning in detectionWarnings" :key="warning">{{ warning }}</li>
              </ul>
            </div>

            <dl v-if="detectionEvidence.length" class="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-2">
              <div v-for="item in detectionEvidence" :key="item.key" class="min-w-0">
                <dt class="font-semibold text-slate-600">{{ item.label }}</dt>
                <dd class="font-mono text-[10px] text-slate-500 break-words mt-0.5">{{ item.value }}</dd>
              </div>
            </dl>

            <div v-if="detectedFiles.length">
              <div class="font-semibold text-slate-600 mb-1">Detected files</div>
              <div class="flex flex-wrap gap-1.5">
                <code v-for="file in detectedFiles" :key="file" class="rounded border border-slate-200 bg-white px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                  {{ file }}
                </code>
              </div>
            </div>

            <div v-if="detectionAlternatives.length">
              <div class="font-semibold text-slate-600 mb-1">Other detected runtimes</div>
              <div class="flex flex-wrap gap-1.5">
                <span
                  v-for="alternative in detectionAlternatives"
                  :key="alternative.runtime"
                  class="rounded border border-slate-200 bg-white px-1.5 py-0.5 text-[10px] text-slate-600"
                >
                  {{ alternative.runtime }} · {{ formatConfidence(alternative.confidence) }}
                </span>
              </div>
            </div>
          </section>

          <div v-if="reviewPlan.secret_names.length" class="rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-slate-600">
            <div>
              <span class="font-semibold text-slate-700">Encrypted secret slots:</span>
              <code v-for="name in reviewPlan.secret_names" :key="name" class="ml-1 font-mono">{{ name }}</code>
            </div>
            <p class="text-[10px] text-slate-500 mt-1">
              Secret values are encrypted and never returned by the API. Existing values remain masked until they are explicitly replaced.
            </p>
          </div>

          <section class="space-y-3">
            <h3 class="text-xs font-bold text-slate-800 border-b border-slate-200 pb-1.5">Application</h3>
            <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Runtime / framework</label>
                <select v-model="reviewPlan.runtime" class="np-input" :disabled="!canEditPlan || !availableRuntimeOptions.length" @change="onRuntimeChanged">
                  <option v-for="runtime in availableRuntimeOptions" :key="runtime" :value="runtime">
                    {{ runtimeLabel(runtime) }}
                  </option>
                </select>
                <p v-if="!availableRuntimeOptions.length" class="text-[10px] text-rose-600 mt-1">
                  The detected source does not expose a runtime that the deployment backend can deploy.
                </p>
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Runtime version</label>
                <input v-model.trim="reviewPlan.runtime_version" class="np-input font-mono" list="runtime-versions" :disabled="!canEditPlan || isRustRuntime" />
                <datalist id="runtime-versions">
                  <option v-if="reviewPlan.runtime === 'nodejs'" value="18" />
                  <option v-if="reviewPlan.runtime === 'nodejs'" value="20" />
                  <option v-if="reviewPlan.runtime === 'nodejs'" value="22" />
                  <option v-if="reviewPlan.runtime === 'nodejs'" value="18" />
                  <option v-if="reviewPlan.runtime === 'nodejs'" value="24" />
                  <option v-if="reviewPlan.runtime === 'nodejs'" value="26" />
                  <option v-if="reviewPlan.runtime === 'python'" value="3.9" />
                  <option v-if="reviewPlan.runtime === 'python'" value="3.10" />
                  <option v-if="reviewPlan.runtime === 'python'" value="3.11" />
                  <option v-if="reviewPlan.runtime === 'python'" value="3.12" />
                  <option v-if="reviewPlan.runtime === 'python'" value="3.13" />
                  <option v-if="reviewPlan.runtime === 'python'" value="3.14" />
                  <option v-if="reviewPlan.runtime === 'python'" value="3.15" />
                  <option v-if="reviewPlan.runtime === 'python'" value="3.16" />
                  <option v-if="reviewPlan.runtime === 'python'" value="3.17" />
                  <option v-if="reviewPlan.runtime === 'python'" value="3.18" />
                  <option v-if="reviewPlan.runtime === 'python'" value="3.19" />
                  <option v-if="reviewPlan.runtime === 'php'" value="8.1" />
                  <option v-if="reviewPlan.runtime === 'php'" value="8.2" />
                  <option v-if="reviewPlan.runtime === 'php'" value="8.3" />
                  <option v-if="reviewPlan.runtime === 'php'" value="8.4" />
                  <option v-if="reviewPlan.runtime === 'laravel'" value="8.1" />
                  <option v-if="reviewPlan.runtime === 'laravel'" value="8.2" />
                  <option v-if="reviewPlan.runtime === 'laravel'" value="8.3" />
                  <option v-if="reviewPlan.runtime === 'laravel'" value="8.4" />
                  <option v-if="isRustRuntime" value="stable" />
                  <option v-if="isRustRuntime" value="1.99" />
                </datalist>
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Container port</label>
                <input v-model.number="reviewPlan.container_port" type="number" min="1000" max="65535" class="np-input font-mono" :disabled="!canEditPlan || isLaravelRust" />
                <p v-if="isLaravelRust" class="mt-1 text-[10px] text-slate-500">The Laravel Rust runtime contract fixes the listener on port 3000.</p>
              </div>
            </div>
            <div v-if="!isRustRuntime">
              <label class="block text-[11px] font-semibold text-slate-600 mb-1">Document root</label>
              <input v-model.trim="reviewPlan.document_root" class="np-input font-mono" placeholder="public" :disabled="!canEditPlan" />
            </div>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div v-if="!isRustRuntime" class="space-y-2">
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Build command</label>
                <input v-model.trim="reviewPlan.build_command" class="np-input font-mono" placeholder="npm run build" :disabled="!canEditPlan" />
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Start command</label>
                <input v-model.trim="reviewPlan.start_command" class="np-input font-mono" :placeholder="isRustRuntime ? '/app/bin/application' : 'npm start'" :disabled="!canEditPlan" />
              </div>
            </div>
            <div v-if="isRustRuntime || isLaravelRuntime" class="space-y-2">
              <label class="block text-[11px] font-semibold text-slate-600 mb-1">Frontend build commands (one per line)</label>
              <textarea
                :value="reviewPlan.frontend_build_commands.join('\n')"
                rows="3"
                class="np-input font-mono"
                placeholder="npm ci --audit=false --fund=false"
                :disabled="!canEditPlan"
                @input="setCommandList('frontend_build_commands', $event)"
              />
              <p class="text-[10px] text-slate-500">Commands run in the listed order in the frontend stage of the image, before the application build.</p>
            </div>
            <div v-if="isRustRuntime" class="space-y-2">
              <label class="block text-[11px] font-semibold text-slate-600 mb-1">Cargo build command</label>
              <input
                :value="reviewPlan.build_commands[0] || ''"
                class="np-input font-mono"
                placeholder="cargo build --release"
                disabled
              />
              <p class="text-[10px] text-slate-500">A Rust plan requires exactly one <code class="font-mono">cargo build --release</code> command. Shell operators are rejected by the API.</p>
            </div>
            <div>
              <label class="block text-[11px] font-semibold text-slate-600 mb-1">Deploy commands (one per line)</label>
              <textarea
                :value="reviewPlan.deploy_commands.join('\n')"
                rows="3"
                class="np-input font-mono"
                :placeholder="isLaravelRust ? '/app/bin/application migrate --force' : (isLaravelRuntime ? 'php artisan migrate --force' : 'Optional one-shot command')"
                :disabled="!canEditPlan"
                @input="setCommandList('deploy_commands', $event)"
              />
              <p class="text-[10px] text-slate-500 mt-1">Deploy commands run inside the application container after database provisioning and before the new release serves traffic.</p>
            </div>
            <div>
              <label class="block text-[11px] font-semibold text-slate-600 mb-1">Health check path</label>
              <input v-model.trim="reviewPlan.health_check_path" class="np-input font-mono" :placeholder="isLaravelRust ? '/up' : '/'" :disabled="!canEditPlan || isLaravelRust" />
              <p v-if="isLaravelRust" class="mt-1 text-[10px] text-slate-500">The Laravel Rust runtime contract fixes the health endpoint at /up.</p>
            </div>
            <div v-if="isRustRuntime" class="space-y-2 rounded-md border border-slate-200 bg-slate-50 p-3">
              <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
                <div>
                  <label class="block text-[11px] font-semibold text-slate-600 mb-1">Binary name</label>
                  <input v-model.trim="reviewPlan.binary_name" class="np-input font-mono" placeholder="application" disabled />
                </div>
                <div>
                  <label class="block text-[11px] font-semibold text-slate-600 mb-1">Node.js build version</label>
                  <input v-model.trim="reviewPlan.node_version" class="np-input font-mono" placeholder="22.18.0" :disabled="!canEditPlan" />
                </div>
                <div>
                  <label class="block text-[11px] font-semibold text-slate-600 mb-1">Cargo features</label>
                  <input
                    :value="reviewPlan.cargo_features.join(', ')"
                    class="np-input font-mono"
                    placeholder="database-mysql, redis"
                    disabled
                    @input="setCargoFeatures"
                  />
                </div>
              </div>
              <p class="text-[10px] text-slate-500">The Rust toolchain, binary name, and Cargo features are source-derived and read-only. The Node.js frontend build version is operator-editable.</p>
            </div>
            <div v-if="isLaravelRuntime" class="space-y-2 rounded-md border border-slate-200 bg-slate-50 p-3">
              <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
                <div>
                  <label class="block text-[11px] font-semibold text-slate-600 mb-1">Node.js build version</label>
                  <input v-model.trim="reviewPlan.node_version" class="np-input font-mono" placeholder="24.23.0" :disabled="!canEditPlan" />
                </div>
              </div>
              <p class="text-[10px] text-slate-500">The frontend assets of the application are built by a separate Node.js stage of the image. The PHP runtime serves the public directory of the framework.</p>
            </div>
          </section>

          <section v-if="isLaravelRust" class="rounded-lg border border-violet-200 bg-violet-50/40 p-3 space-y-3">
            <div>
              <h3 class="text-xs font-bold text-slate-800">Laravel application</h3>
              <p class="text-[10px] text-slate-500 mt-0.5">
                The options of the framework. They are part of the approved plan and run before the release serves traffic.
              </p>
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <label class="flex items-start gap-2 rounded border border-slate-200 bg-white p-2.5 cursor-pointer">
                <input v-model="reviewPlan.laravel.run_migrations" type="checkbox" class="accent-emerald-600 mt-0.5" :disabled="!canEditPlan || !reviewPlan.database.enabled" />
                <span>
                  <span class="block font-semibold text-slate-700">Run migrations</span>
                  <span class="block text-[10px] text-slate-500 mt-0.5">Apply the database migrations of the release.</span>
                </span>
              </label>
              <label class="flex items-start gap-2 rounded border border-slate-200 bg-white p-2.5 cursor-pointer">
                <input v-model="reviewPlan.laravel.optimize" type="checkbox" class="accent-emerald-600 mt-0.5" :disabled="!canEditPlan" />
                <span>
                  <span class="block font-semibold text-slate-700">Clear the cache</span>
                  <span class="block text-[10px] text-slate-500 mt-0.5">Laravel Rust compiles its configuration, routes and views while it starts, so the release clears the application cache instead.</span>
                </span>
              </label>
              <label class="flex items-start gap-2 rounded border border-slate-200 bg-white p-2.5 cursor-pointer">
                <input v-model="reviewPlan.laravel.storage_link" type="checkbox" class="accent-emerald-600 mt-0.5" :disabled="!canEditPlan" />
                <span>
                  <span class="block font-semibold text-slate-700">Storage link</span>
                  <span class="block text-[10px] text-slate-500 mt-0.5">Publish the public storage directory of the release.</span>
                </span>
              </label>
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-4 gap-3">
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Log level</label>
                <select v-model="reviewPlan.laravel.log_level" class="np-input" :disabled="!canEditPlan">
                  <option value="debug">debug</option>
                  <option value="info">info</option>
                  <option value="notice">notice</option>
                  <option value="warning">warning</option>
                  <option value="error">error</option>
                  <option value="critical">critical</option>
                </select>
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Cache store</label>
                <select v-model="reviewPlan.laravel.cache_store" class="np-input font-mono" :disabled="!canEditPlan">
                  <option v-for="store in LARAVEL_CACHE_STORES" :key="store" :value="store">{{ store }}</option>
                </select>
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Session driver</label>
                <select v-model="reviewPlan.laravel.session_driver" class="np-input font-mono" :disabled="!canEditPlan">
                  <option v-for="driver in LARAVEL_SESSION_DRIVERS" :key="driver" :value="driver">{{ driver }}</option>
                </select>
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Queue connection</label>
                <select v-model="reviewPlan.laravel.queue_connection" class="np-input font-mono" :disabled="!canEditPlan">
                  <option v-for="connection in LARAVEL_QUEUE_CONNECTIONS" :key="connection" :value="connection">{{ connection }}</option>
                </select>
              </div>
            </div>
            <p v-if="!reviewPlan.database.enabled" class="text-[10px] text-amber-700">
              The migrations only run when the release has a database. Enable the database of the plan to migrate the schema.
            </p>
          </section>

          <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
            <section class="rounded-lg border border-slate-200 p-3 space-y-3">
              <div class="flex items-center justify-between">
                <h3 class="text-xs font-bold text-slate-800 flex items-center gap-1.5">
                  <Database class="w-3.5 h-3.5 text-blue-600" />
                  Database
                </h3>
                <label class="flex items-center gap-1.5 font-medium text-slate-700">
                  <input v-model="reviewPlan.database.enabled" type="checkbox" class="accent-emerald-600" :disabled="!canEditPlan" />
                  Enable
                </label>
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Engine</label>
                <select v-model="reviewPlan.database.engine" class="np-input" :disabled="!canEditPlan || !reviewPlan.database.enabled">
                  <option value="mariadb">MariaDB</option>
                  <option value="postgresql">PostgreSQL</option>
                </select>
              </div>
            </section>

            <section class="rounded-lg border border-slate-200 p-3 space-y-3">
              <div class="flex items-center justify-between">
                <h3 class="text-xs font-bold text-slate-800 flex items-center gap-1.5">
                  <Mail class="w-3.5 h-3.5 text-violet-600" />
                  Mail
                </h3>
                <label class="flex items-center gap-1.5 font-medium text-slate-700">
                  <input v-model="reviewPlan.mail.enabled" type="checkbox" class="accent-emerald-600" :disabled="!canEditPlan" />
                  Enable
                </label>
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-600 mb-1">Mode</label>
                <select v-model="reviewPlan.mail.mode" class="np-input" :disabled="!canEditPlan || !reviewPlan.mail.enabled">
                  <option value="local">Local mailer</option>
                  <option value="smtp">SMTP relay</option>
                </select>
              </div>
              <div v-if="reviewPlan.mail.enabled && reviewPlan.mail.mode === 'smtp'" class="grid grid-cols-2 gap-2">
                <div class="col-span-2">
                  <label class="block text-[11px] font-semibold text-slate-600 mb-1">SMTP host</label>
                  <input v-model.trim="reviewPlan.mail.host" class="np-input font-mono" placeholder="smtp.example.com" :disabled="!canEditPlan" />
                </div>
                <div>
                  <label class="block text-[11px] font-semibold text-slate-600 mb-1">Port</label>
                  <input v-model.number="reviewPlan.mail.port" type="number" min="1" max="65535" class="np-input font-mono" :disabled="!canEditPlan" />
                </div>
                <div>
                  <label class="block text-[11px] font-semibold text-slate-600 mb-1">Username</label>
                  <input v-model.trim="reviewPlan.mail.username" class="np-input" :disabled="!canEditPlan" />
                </div>
              </div>
              <p v-if="reviewPlan.mail.enabled && reviewPlan.mail.mode === 'smtp'" class="text-[10px] text-slate-500">
                For an authenticated relay, add a secret environment variable such as <code class="font-mono">SMTP_PASSWORD</code>. The password is stored encrypted and injected through a Docker secret file.
              </p>
            </section>
          </div>

          <section class="rounded-lg border border-slate-200 p-3">
            <div class="flex items-center justify-between gap-2 mb-3">
              <h3 class="text-xs font-bold text-slate-800">Network & security</h3>
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <label class="flex items-start gap-2 rounded border border-slate-200 p-2.5" :class="routeSupportsTls || reviewPlan.enable_tls ? 'cursor-pointer' : 'opacity-60'">
                <input v-model="reviewPlan.enable_tls" type="checkbox" class="accent-emerald-600 mt-0.5" :disabled="!canEditPlan || (!routeSupportsTls && !reviewPlan.enable_tls)" @change="onTlsChanged" />
                <span>
                  <span class="block font-semibold text-slate-700">Enable TLS</span>
                  <span class="block text-[10px] text-slate-500 mt-0.5">
                    {{ routeSupportsTls ? 'Issue a TLS certificate.' : 'The route of this deployment cannot receive a certificate. Turn it off to publish the release under this route.' }}
                  </span>
                </span>
              </label>
              <label class="flex items-start gap-2 rounded border border-slate-200 p-2.5" :class="routeSupportsTls && reviewPlan.enable_tls ? 'cursor-pointer' : 'opacity-60'">
                <input v-model="reviewPlan.force_https" type="checkbox" class="accent-emerald-600 mt-0.5" :disabled="!canEditPlan || !reviewPlan.enable_tls || !routeSupportsTls" />
                <span>
                  <span class="block font-semibold text-slate-700">Force HTTPS</span>
                  <span class="block text-[10px] text-slate-500 mt-0.5">Redirect HTTP traffic.</span>
                </span>
              </label>
              <label class="flex items-start gap-2 rounded border border-slate-200 p-2.5" :class="routeSupportsTls ? 'cursor-pointer' : 'opacity-60'">
                <input v-model="reviewPlan.create_dns_record" type="checkbox" class="accent-emerald-600 mt-0.5" :disabled="!canEditPlan || !routeSupportsTls" />
                <span>
                  <span class="block font-semibold text-slate-700">Create DNS record</span>
                  <span class="block text-[10px] text-slate-500 mt-0.5">
                    {{ routeSupportsTls ? 'Point the domain to this node.' : 'The route is published under an address or on a port of its own, so it has no DNS record.' }}
                  </span>
                </span>
              </label>
            </div>
          </section>

          <section class="rounded-lg border border-slate-200 p-3 space-y-3">
            <div class="flex items-center justify-between gap-2">
              <div>
                <h3 class="text-xs font-bold text-slate-800">Environment variables</h3>
                <p v-if="maskedEnvironmentCount" class="text-[10px] text-amber-700 mt-0.5">
                  {{ maskedEnvironmentCount }} secret value{{ maskedEnvironmentCount === 1 ? ' is' : 's are' }} masked. Leave them unchanged to preserve the existing secret.
                </p>
                <p class="text-[10px] text-slate-500 mt-0.5">
                  Secret-looking names are encrypted before storage. Secret values are never returned by the API.
                </p>
              </div>
              <button v-if="canEditPlan" class="np-btn-secondary" @click="addEnvironmentRow">
                <Plus class="w-3.5 h-3.5" />
                <span>Add variable</span>
              </button>
            </div>
            <div v-if="!environmentRows.length" class="rounded border border-dashed border-slate-300 py-4 text-center text-slate-400">
              No environment variables configured.
            </div>
            <div v-else class="space-y-2">
              <div v-for="row in environmentRows" :key="row.id" class="grid grid-cols-[minmax(0,1fr)_minmax(0,1.6fr)_auto] gap-2 items-center">
                <input v-model.trim="row.key" class="np-input font-mono" placeholder="VARIABLE_NAME" :disabled="!canEditPlan" @input="onEnvironmentKeyChanged(row)" />
                <input
                  v-model="row.value"
                  class="np-input font-mono"
                  :type="environmentInputType(row)"
                  :autocomplete="isSecretEnvironmentName(row.key) ? 'new-password' : 'off'"
                  placeholder="Value"
                  :disabled="!canEditPlan"
                />
                <button v-if="canEditPlan" class="p-2 text-rose-600 hover:text-rose-800" title="Remove environment variable" @click="removeEnvironmentRow(row.id)">
                  <Trash2 class="w-3.5 h-3.5" />
                </button>
              </div>
            </div>
          </section>

          <section v-if="canApprovePlan" class="rounded-lg border p-3" :class="approvalConfirmed ? 'border-emerald-300 bg-emerald-50/50' : 'border-slate-200 bg-slate-50'">
            <label class="flex items-start gap-2 cursor-pointer">
              <input v-model="approvalConfirmed" type="checkbox" class="accent-emerald-600 mt-0.5" :disabled="!canApprovePlan" />
              <span>
                <span class="block font-semibold text-slate-800">I have reviewed the complete deployment plan and want to approve it.</span>
                <span class="block text-[10px] text-slate-500 mt-0.5">
                  Approval locks the current plan. The approved plan hash is used when the deployment starts.
                </span>
              </span>
            </label>
          </section>
          <div v-else class="rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-[10px] text-slate-500">
            <template v-if="!canWrite">Your account does not have permission to approve deployment plans.</template>
            <template v-else-if="deploymentStatus(reviewDetail) === 'deploying'">The plan is locked while the deployment is running.</template>
            <template v-else-if="['approved', 'failed'].includes(deploymentStatus(reviewDetail))">This plan is approved. Editing it returns the deployment to review and requires a new approval.</template>
            <template v-else-if="deploymentStatus(reviewDetail) === 'succeeded'">This deployment is running. Editing its plan returns it to review and requires a new approval.</template>
            <template v-else-if="deploymentStatus(reviewDetail) === 'cancelled'">This deployment is no longer running. Editing its plan returns it to review and requires a new approval.</template>
            <template v-else>Only a deployment in review can be approved.</template>
          </div>
        </div>

        <div class="px-5 py-3 border-t border-slate-200 flex flex-wrap items-center justify-between gap-2 bg-slate-50">
          <div class="text-[10px] text-slate-500">
            <template v-if="planDirty"><span class="text-amber-700 font-semibold">Unsaved plan changes.</span> Save them before approval.</template>
            <template v-else-if="approvedPlanHash">Approved plan <code class="font-mono">{{ shortHash(approvedPlanHash) }}</code></template>
            <template v-else>Plan <code class="font-mono">{{ shortHash(planHash) }}</code></template>
          </div>
          <div class="flex flex-wrap items-center justify-end gap-2">
            <button class="np-btn-secondary" :disabled="isDeploying" @click="closeReviewModal">Close</button>
            <button
              v-if="canEditPlan"
              class="np-btn-secondary"
              :disabled="savingPlan || planDirty === false"
              @click="savePlan"
            >
              <Loader2 v-if="savingPlan" class="w-3.5 h-3.5 animate-spin" />
              <span>{{ savingPlan ? 'Saving…' : 'Save changes' }}</span>
            </button>
            <button
              v-if="canApprovePlan"
              class="np-btn-primary"
              :disabled="approvingPlan || !approvalConfirmed || planDirty || !planHash"
              @click="approvePlan"
            >
              <Loader2 v-if="approvingPlan" class="w-3.5 h-3.5 animate-spin" />
              <ShieldCheck v-else class="w-3.5 h-3.5" />
              <span>{{ approvingPlan ? 'Approving…' : 'Approve plan' }}</span>
            </button>
            <button
              v-if="canDeployCurrent"
              class="np-btn-primary"
              :disabled="isDeploying || !approvedPlanHash"
              @click="deployDeployment(reviewDetail)"
            >
              <Loader2 v-if="isDeploying" class="w-3.5 h-3.5 animate-spin" />
              <Rocket v-else class="w-3.5 h-3.5" />
              <span>{{ isDeploying ? 'Deploying…' : 'Deploy' }}</span>
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- Deployment Log Console -->
    <div v-if="showConsole" class="fixed inset-0 bg-black/60 flex items-center justify-center z-[60] p-4" @click.self="showConsole = false">
      <div class="bg-slate-950 rounded-lg shadow-2xl border border-slate-700 w-full max-w-5xl h-[82vh] flex flex-col overflow-hidden">
        <div class="px-4 py-3 border-b border-slate-800 flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2 min-w-0">
            <Terminal class="w-4 h-4 text-emerald-400" />
            <div class="min-w-0">
              <h2 class="text-xs font-bold text-white truncate">{{ consoleTitle }}</h2>
              <p class="text-[10px] text-slate-400 mt-0.5">{{ consoleSubtitle }}</p>
            </div>
          </div>
          <div class="flex items-center gap-2">
            <span
              v-if="consoleMode === 'live' && streamIsRunning"
              class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded border border-blue-500/40 bg-blue-500/10 text-blue-300 text-[10px] font-semibold"
            >
              <span class="w-1.5 h-1.5 rounded-full bg-blue-400 animate-pulse" />
              Streaming
            </span>
            <span
              v-else-if="consoleMode === 'live' && streamCancellationPending"
              class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded border border-amber-500/40 bg-amber-500/10 text-amber-200 text-[10px] font-semibold"
            >
              <Loader2 class="w-3 h-3 animate-spin" />
              Cancellation pending
            </span>
            <span
              v-else-if="consoleMode === 'live' && streamIsDone && streamStatus"
              class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded border text-[10px] font-semibold"
              :class="streamStatus === 'failed'
                ? 'border-rose-500/40 bg-rose-500/10 text-rose-300'
                : (streamStatus === 'cancelled'
                  ? 'border-slate-500/40 bg-slate-500/10 text-slate-300'
                  : 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300')"
            >
              <CheckCircle2 v-if="streamStatus === 'succeeded'" class="w-3 h-3" />
              <AlertCircle v-else-if="streamStatus === 'failed'" class="w-3 h-3" />
              <X v-else class="w-3 h-3" />
              {{ statusLabel(streamStatus) }}
            </span>
            <span
              v-else-if="consoleMode === 'live' && streamError"
              class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded border border-rose-500/40 bg-rose-500/10 text-rose-300 text-[10px] font-semibold"
            >
              <AlertCircle class="w-3 h-3" />
              Failed
            </span>
            <span
              v-else-if="consoleMode === 'historical'"
              class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded border border-slate-500/40 bg-slate-500/10 text-slate-300 text-[10px] font-semibold"
            >
              <FileText class="w-3 h-3" />
              Historical logs
            </span>
            <button
              v-if="consoleMode === 'historical' && activeDeploymentId !== null"
              class="np-btn-secondary"
              @click="returnToLiveConsole"
            >
              Return to live log
            </button>
            <button v-if="streamIsRunning" class="np-btn-secondary" @click="cancelDeploymentStream">Cancel deployment</button>
            <button class="np-btn-secondary" @click="showConsole = false">Close</button>
          </div>
        </div>

        <div ref="consoleElement" class="flex-1 overflow-y-auto bg-slate-950 p-4 font-mono text-[11px] leading-relaxed">
          <div v-if="logsLoading" class="h-full flex items-center justify-center text-slate-500">
            <Loader2 class="w-4 h-4 animate-spin mr-2" />
            Loading deployment logs…
          </div>
          <div v-else-if="!displayedConsoleLines.length" class="h-full flex items-center justify-center text-slate-500">
            No log output has been received.
          </div>
          <div v-for="(line, index) in displayedConsoleLines" :key="`${line.timestamp}-${index}`" class="flex gap-2 py-0.5 hover:bg-white/[0.025]">
            <span class="text-slate-600 shrink-0 select-none">{{ formatConsoleTime(line.timestamp) }}</span>
            <span class="text-slate-700 shrink-0 select-none" :class="line.stream === 'stderr' ? 'text-rose-400' : 'text-sky-500'">{{ line.stream.toUpperCase() }}</span>
            <span class="whitespace-pre-wrap break-all" :class="line.stream === 'stderr' ? 'text-rose-200' : (line.stream === 'system' ? 'text-emerald-300' : 'text-slate-200')">{{ line.text }}</span>
          </div>
        </div>

        <div class="px-4 py-2 border-t border-slate-800 flex flex-wrap items-center justify-between gap-2 text-[10px] text-slate-500 font-mono">
          <span>{{ displayedConsoleLines.length }} line{{ displayedConsoleLines.length === 1 ? '' : 's' }}</span>
          <span v-if="streamReturnCode !== null">Exit code: {{ streamReturnCode }}</span>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import {
  AlertCircle,
  Archive,
  CheckCircle2,
  Database,
  ExternalLink,
  FileText,
  GitBranch,
  Globe,
  KeyRound,
  Loader2,
  Mail,
  Pencil,
  Plus,
  RefreshCw,
  Rocket,
  ShieldCheck,
  Terminal,
  Trash2,
  Upload,
  X,
} from 'lucide-vue-next'
import { useAuthStore } from '~/stores/auth'
import type { DeploymentConsoleLine, DeploymentLogStream, DeploymentStatus, DeploymentTerminalStatus } from '~/composables/useDeploymentStream'

type Runtime = 'nodejs' | 'python' | 'php' | 'laravel' | 'rust' | 'laravel-rust'
type DatabaseEngine = 'mariadb' | 'postgresql'
type MailMode = 'local' | 'smtp'
type CredentialKind = 'pat' | 'ssh_key'
type DeploymentId = number | string
type CommandListKey = 'build_commands' | 'frontend_build_commands' | 'deploy_commands'

const SUPPORTED_RUNTIMES: Runtime[] = ['nodejs', 'python', 'php', 'laravel', 'rust', 'laravel-rust']
const RUNTIME_LABELS: Record<Runtime, string> = {
  nodejs: 'Node.js',
  python: 'Python',
  php: 'PHP',
  laravel: 'Laravel',
  rust: 'Rust',
  'laravel-rust': 'Laravel Rust',
}
const RUNTIME_VERSION_PATTERNS: Record<Runtime, RegExp> = {
  nodejs: /^(?:18|20|22|24|26)(?:\.\d+){0,2}$/,
  python: /^3\.(?:9|1[0-9])(?:\.\d+){0,2}$/,
  php: /^8\.[1-4](?:\.\d+){0,2}$/,
  laravel: /^8\.[1-4](?:\.\d+){0,2}$/,
  rust: /^(?:stable|1\.\d+(?:\.\d+){0,2})$/,
  'laravel-rust': /^(?:stable|1\.\d+(?:\.\d+){0,2})$/,
}
// The drivers the Laravel Rust framework knows. It refuses an unknown
// driver while it boots, so the plan only offers these names.
const LARAVEL_CACHE_STORES = ['memory', 'database', 'redis', 'discard', 'failover']
const LARAVEL_SESSION_DRIVERS = ['file', 'database', 'redis', 'cookie', 'memory']
const LARAVEL_QUEUE_CONNECTIONS = ['database', 'redis', 'sqs', 'sync', 'discard']

interface DeploymentPlan {
  runtime: Runtime
  runtime_version: string
  document_root: string
  build_command: string
  build_commands: string[]
  frontend_build_commands: string[]
  deploy_commands: string[]
  start_command: string
  binary_name: string
  cargo_features: string[]
  node_version: string
  secret_names: string[]
  container_port: number
  health_check_path: string
  database: {
    enabled: boolean
    engine: DatabaseEngine
  }
  mail: {
    enabled: boolean
    mode: MailMode
    host: string
    port: number
    username: string
  }
  laravel: {
    run_migrations: boolean
    optimize: boolean
    storage_link: boolean
    log_level: string
    cache_store: string
    session_driver: string
    queue_connection: string
  }
  enable_tls: boolean
  force_https: boolean
  create_dns_record: boolean
  environment: Record<string, string>
}

interface DeploymentDetection {
  confidence?: number
  warnings?: string[]
  evidence?: Record<string, unknown>
  detected_files?: string[]
  alternatives?: Array<{
    runtime: string
    confidence?: number
  }>
}

interface DeploymentDetail {
  id: DeploymentId
  name?: string
  domain?: string
  binding_type?: string
  bind_port?: number
  route?: string
  url?: string
  source_type?: string
  source?: unknown
  status?: string
  runtime?: string
  runtime_version?: string
  plan?: DeploymentPlan
  detected_plan?: Partial<DeploymentPlan>
  detection?: DeploymentDetection
  approved_plan?: Partial<DeploymentPlan> & { hash?: string }
  plan_hash?: string
  approved_plan_hash?: string
  created_at?: string
  updated_at?: string
  error?: string | null
  [key: string]: unknown
}

interface DeploymentSummary {
  id: DeploymentId
  name?: string
  domain?: string
  binding_type?: string
  bind_port?: number
  route?: string
  url?: string
  source_type?: string
  source?: unknown
  status?: string
  runtime?: string
  runtime_version?: string
  plan?: Partial<DeploymentPlan>
  detected_plan?: Partial<DeploymentPlan>
  detection?: DeploymentDetection
  approved_plan?: Partial<DeploymentPlan> & { hash?: string }
  plan_hash?: string
  approved_plan_hash?: string
  created_at?: string
  updated_at?: string
  error?: string | null
  [key: string]: unknown
}

interface DeploymentCredential {
  id: DeploymentId
  name: string
  kind: CredentialKind
  scope: string
  has_secret: boolean
  fingerprint?: string | null
  created_at?: string
}

interface DeploymentLogEntry {
  id: DeploymentId
  stream: string
  message: string
  created_at: string
  sequence: number
}

interface EnvironmentRow {
  id: number
  key: string
  value: string
  secret: boolean
}

const MASKED_SECRET = '********'
const SECRET_ENV_NAME_RE = /(?:PASS|PASSWORD|PASSWD|SECRET|TOKEN|PRIVATE[_-]?KEY|API[_-]?KEY|APP[_-]?KEY|CREDENTIAL|DATABASE[_-]?URL|DB[_-]?URL|REDIS[_-]?URL|CONNECTION[_-]?STRING|DSN|SESSION[_-]?KEY|ENCRYPTION[_-]?KEY|AWS[_-]?SECRET[_-]?ACCESS[_-]?KEY)/i
const ENV_NAME_RE = /^[A-Z_][A-Z0-9_]{0,127}$/
const DEPLOYMENT_COMMAND_RE = /^[A-Za-z0-9_@%+=:,./ -]+$/
const DEPLOYMENT_COMMAND_META_RE = /[;&|<>`$\n\r\0]/
const DOCUMENT_ROOT_RE = /^[A-Za-z0-9._-]+(?:\/[A-Za-z0-9._-]+)*$/
const NODE_VERSION_RE = /^\d+(?:\.\d+){0,2}$/
const BINARY_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/
const FEATURE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/
const RESERVED_ENV_NAMES = new Set([
  'APP_DEBUG', 'APP_ENV', 'APP_URL', 'BASH_ENV', 'CARGO_HOME',
  'CARGO_NET_GIT_FETCH_WITH_CLI', 'CARGO_NET_OFFLINE', 'CARGO_TARGET_DIR',
  'CDPATH', 'ENV', 'GCONV_PATH', 'HOST', 'IFS', 'LD_AUDIT', 'LD_LIBRARY_PATH',
  'LD_PRELOAD', 'NODE_OPTIONS', 'PATH', 'PORT', 'PYTHONHOME', 'PYTHONPATH',
  'PYTHONSTARTUP', 'RUSTFLAGS', 'RUSTUP_TOOLCHAIN', 'SERVER_HOST',
  'SERVER_PORT', 'SERVER_SHUTDOWN_TIMEOUT', 'SHELL',
])
const HEALTH_CHECK_PATH_RE = /^\/[A-Za-z0-9._~!$&()*+,;=:@/%-]*$/
const TERMINAL_DEPLOYMENT_STATUSES: DeploymentTerminalStatus[] = ['succeeded', 'failed', 'cancelled']
const CANCELLATION_POLL_INTERVAL_MS = 500
const auth = useAuthStore()
const { apiFetch } = useApi()
const stream = useDeploymentStream()
const streamLines = stream.lines
const streamIsRunning = stream.isRunning
const streamIsDone = stream.isDone
const streamError = stream.error
const streamReturnCode = stream.returnCode
const streamStatus = stream.status
const streamCancellationPending = stream.cancellationPending

const canRead = computed(() => auth.can('deployments:read'))
const canWrite = computed(() => auth.can('deployments:write'))
const canDelete = computed(() => auth.can('deployments:delete'))
const canBrowseFiles = computed(() => auth.can('files:read'))

const deployments = ref<DeploymentSummary[]>([])
const isLoading = ref(false)
const globalError = ref('')
const notice = ref('')
const search = ref('')
const lastLoadedAt = ref('')

const showNewModal = ref(false)
const credentialManagerOnly = ref(false)
const newDeploymentTab = ref<'archive' | 'git'>('archive')
const newDeploymentError = ref('')
const isCreating = ref(false)
const archiveFile = ref<File | null>(null)
// The route of a new deployment: a name on the standard web ports, a name on
// a port of its own, or the address of the node on a port of its own.
type RouteKind = 'domain' | 'domain_port' | 'ip_port'
const archiveForm = reactive({
  name: '',
  domain: '',
  route_kind: 'domain' as RouteKind,
  bind_port: 8080,
})
const gitForm = reactive<{
  name: string
  domain: string
  route_kind: RouteKind
  bind_port: number
  repository_url: string
  branch: string
  credential_id: DeploymentId | null
}>({
  name: '',
  domain: '',
  route_kind: 'domain',
  bind_port: 8080,
  repository_url: '',
  branch: '',
  credential_id: null,
})

const credentials = ref<DeploymentCredential[]>([])
const credentialsLoading = ref(false)
const credentialSaving = ref(false)
const credentialBusyId = ref<DeploymentId | null>(null)
const credentialError = ref('')
const showCredentialForm = ref(false)
const editingCredentialId = ref<DeploymentId | null>(null)
const credentialDraft = reactive({
  name: '',
  kind: 'pat' as CredentialKind,
  scope: '',
  secret: '',
  private_key: '',
  known_hosts: '',
})

const showReviewModal = ref(false)
const reviewDetail = ref<DeploymentDetail | null>(null)
const reviewError = ref('')
const openingDetailId = ref<DeploymentId | null>(null)
const openingSourceId = ref<DeploymentId | null>(null)
const savingPlan = ref(false)
const approvingPlan = ref(false)
const approvalConfirmed = ref(false)
const savedPlanSnapshot = ref('')
const editingRoute = ref(false)
const savingRoute = ref(false)
const routeForm = reactive({
  route_kind: 'domain' as 'domain' | 'domain_port' | 'ip_port',
  domain: '',
  bind_port: 8080,
})
let environmentRowId = 0

const reviewPlan = reactive<DeploymentPlan>(defaultPlan())
const environmentRows = ref<EnvironmentRow[]>([])

const showConsole = ref(false)
const consoleTitle = ref('Deployment Log')
const consoleSubtitle = ref('')
const liveConsoleTitle = ref('Deployment Log')
const liveConsoleSubtitle = ref('')
const consoleElement = ref<HTMLElement | null>(null)
const logsLoading = ref(false)
const isDeploying = ref(false)
const consoleMode = ref<'live' | 'historical'>('live')
const historicalConsoleLines = ref<DeploymentConsoleLine[]>([])
const displayedConsoleLines = computed(() => (
  consoleMode.value === 'historical' ? historicalConsoleLines.value : streamLines.value
))
const activeDeploymentId = ref<DeploymentId | null>(null)

const filteredDeployments = computed(() => {
  const query = search.value.trim().toLowerCase()
  if (!query) return deployments.value
  return deployments.value.filter((deployment) => {
    return [
      deployment.name,
      deployment.domain,
      deploymentRoute(deployment),
      deployment.status,
      sourceType(deployment),
      deploymentRuntime(deployment),
    ].some((value) => String(value || '').toLowerCase().includes(query))
  })
})

const detectedSourcePlan = computed(() => reviewDetail.value?.detected_plan)
const availableRuntimeOptions = computed<Runtime[]>(() => {
  const detected = detectedSourcePlan.value
  if (!detected?.runtime) return []

  const selected = String(detected.runtime).trim().toLowerCase()
  if (!SUPPORTED_RUNTIMES.includes(selected as Runtime)) return []

  const options = new Set<Runtime>([selected as Runtime])
  const alternatives = reviewDetail.value?.detection?.alternatives || []
  for (const alternative of alternatives) {
    const runtime = String(alternative.runtime || '').trim().toLowerCase()
    if (!SUPPORTED_RUNTIMES.includes(runtime as Runtime)) continue

    // Rust metadata is source-derived. The scanner's selected plan does not
    // contain the binary/toolchain/features of an alternative Rust source, so
    // those combinations cannot be constructed safely in the UI. A Node.js
    // manifest beside Rust is a frontend build input, not an alternative app.
    if (runtime === 'rust' || runtime === 'laravel-rust') continue
    if ((selected === 'rust' || selected === 'laravel-rust') && runtime === 'nodejs') continue
    // The frontend assets of a Laravel application are built by a separate
    // stage of the image.  A Node.js manifest beside it is not an alternative
    // application runtime.
    if (selected === 'laravel' && runtime === 'nodejs') continue

    options.add(runtime as Runtime)
  }
  return Array.from(options)
})
const isRustRuntime = computed(() => reviewPlan.runtime === 'rust' || reviewPlan.runtime === 'laravel-rust')
const isLaravelRust = computed(() => reviewPlan.runtime === 'laravel-rust')
const isLaravelRuntime = computed(() => reviewPlan.runtime === 'laravel')
// A certificate is issued for a name that is reachable on the standard HTTP
// port.  A route under a server address or on a port of its own cannot
// receive one.
const routeSupportsTls = computed(() => {
  const bindingType = deploymentBindingType(reviewDetail.value)
  const port = Number((reviewDetail.value as Record<string, unknown> | null)?.bind_port || 0)
  return bindingType === 'domain' && !port
})
const planHash = computed(() => planHashFor(reviewDetail.value))
const approvedPlanHash = computed(() => approvedPlanHashFor(reviewDetail.value))
const planDirty = computed(() => savedPlanSnapshot.value !== JSON.stringify(buildPlanPayload()))
const canEditPlan = computed(() => {
  const status = deploymentStatus(reviewDetail.value)
  return canWrite.value && status !== 'deploying'
})
const canApprovePlan = computed(() => {
  const status = deploymentStatus(reviewDetail.value)
  return canWrite.value && status === 'review'
})
const canDeployCurrent = computed(() => {
  const status = deploymentStatus(reviewDetail.value)
  return canWrite.value && ['approved', 'failed'].includes(status) && Boolean(approvedPlanHash.value)
})
const maskedEnvironmentCount = computed(() => environmentRows.value.filter((row) => isMaskedValue(row.value)).length)

const detectionConfidence = computed<number | null>(() => {
  const confidence = reviewDetail.value?.detection?.confidence
  return typeof confidence === 'number' && Number.isFinite(confidence) ? confidence : null
})
const detectionWarnings = computed(() => {
  const warnings = reviewDetail.value?.detection?.warnings
  return Array.isArray(warnings) ? warnings.map((warning) => String(warning)).filter(Boolean) : []
})
const detectionEvidence = computed(() => {
  const evidence = reviewDetail.value?.detection?.evidence
  if (!evidence || typeof evidence !== 'object') return []
  return Object.entries(evidence).map(([key, value]) => ({
    key,
    label: key.replace(/_/g, ' ').replace(/\b\w/g, (character) => character.toUpperCase()),
    value: formatDetectionValue(value),
  }))
})
const detectedFiles = computed(() => {
  const files = reviewDetail.value?.detection?.detected_files
  return Array.isArray(files) ? files.map((file) => String(file)).filter(Boolean) : []
})
const detectionAlternatives = computed(() => {
  const alternatives = reviewDetail.value?.detection?.alternatives
  if (!Array.isArray(alternatives)) return []
  return alternatives
    .filter((alternative) => alternative && typeof alternative.runtime === 'string')
    .map((alternative) => ({
      runtime: alternative.runtime,
      confidence: typeof alternative.confidence === 'number' ? alternative.confidence : 0,
    }))
})

function defaultPlan(): DeploymentPlan {
  return {
    runtime: 'nodejs',
    runtime_version: '20.11.0',
    document_root: '',
    build_command: '',
    build_commands: [],
    frontend_build_commands: [],
    deploy_commands: [],
    start_command: 'npm run start',
    binary_name: '',
    cargo_features: [],
    node_version: '',
    secret_names: [],
    container_port: 3000,
    health_check_path: '/',
    database: {
      enabled: false,
      engine: 'mariadb',
    },
    mail: {
      enabled: false,
      mode: 'local',
      host: '',
      port: 25,
      username: '',
    },
    laravel: {
      run_migrations: false,
      optimize: true,
      storage_link: true,
      log_level: 'info',
      cache_store: 'memory',
      session_driver: 'cookie',
      queue_connection: 'sync',
    },
    enable_tls: true,
    force_https: true,
    create_dns_record: true,
    environment: {},
  }
}

function normalizeRuntime(value: unknown): Runtime {
  const runtime = String(value || '').trim().toLowerCase()
  return SUPPORTED_RUNTIMES.includes(runtime as Runtime) ? runtime as Runtime : 'nodejs'
}

function runtimeLabel(runtime: Runtime): string {
  return RUNTIME_LABELS[runtime] || runtime
}

function normalizeStringList(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  return value
    .filter((item) => item !== null && item !== undefined)
    .map((item) => String(item).trim())
    .filter(Boolean)
}

function normalizeLaravelDriver(value: unknown, allowed: string[], fallback: string): string {
  const driver = value == null ? '' : String(value).trim()
  return allowed.includes(driver) ? driver : fallback
}

function defaultHealthCheckPath(runtime: Runtime): string {
  return runtime === 'laravel-rust' ? '/up' : '/'
}

function defaultRuntimeVersion(runtime: Runtime): string {
  const versions: Record<Runtime, string> = {
    nodejs: '24.23.0',
    python: '3.11.0',
    php: '8.2.29',
    laravel: '8.2.29',
    rust: 'stable',
    'laravel-rust': 'stable',
  }
  return versions[runtime]
}

function defaultContainerPort(runtime: Runtime): number {
  return runtime === 'python' || runtime === 'php' || runtime === 'laravel' ? 8000 : 3000
}

function defaultStartCommand(runtime: Runtime): string {
  const commands: Record<Runtime, string> = {
    nodejs: 'npm run start',
    python: 'python main.py',
    php: 'php -S 0.0.0.0:8000',
    laravel: 'php -S 0.0.0.0:8000 -t public /app/nexopanel-router.php',
    rust: '/app/bin/application',
    'laravel-rust': '/app/bin/application',
  }
  return commands[runtime]
}

function normalizePlan(input: unknown): DeploymentPlan {
  const source = input && typeof input === 'object' ? input as Record<string, any> : {}
  const database = source.database && typeof source.database === 'object' ? source.database : {}
  const mail = source.mail && typeof source.mail === 'object' ? source.mail : {}
  const laravel = source.laravel && typeof source.laravel === 'object' ? source.laravel : {}
  const runtime = normalizeRuntime(source.runtime)
  const databaseEngine: DatabaseEngine = database.engine === 'postgresql' ? 'postgresql' : 'mariadb'
  const mailMode: MailMode = mail.mode === 'smtp' ? 'smtp' : 'local'
  const containerPort = Number(source.container_port)
  const mailPort = Number(mail.port)
  const environment: Record<string, string> = {}

  if (source.environment && typeof source.environment === 'object') {
    for (const [key, value] of Object.entries(source.environment as Record<string, unknown>)) {
      environment[key] = value === null || value === undefined ? '' : String(value)
    }
  }

  return {
    runtime,
    runtime_version: source.runtime_version == null || String(source.runtime_version).trim() === ''
      ? defaultRuntimeVersion(runtime)
      : String(source.runtime_version),
    document_root: source.document_root == null ? '' : String(source.document_root),
    build_command: source.build_command == null ? '' : String(source.build_command),
    build_commands: normalizeStringList(source.build_commands),
    frontend_build_commands: normalizeStringList(source.frontend_build_commands),
    deploy_commands: normalizeStringList(source.deploy_commands),
    start_command: source.start_command == null || String(source.start_command).trim() === ''
      ? defaultStartCommand(runtime)
      : String(source.start_command),
    binary_name: source.binary_name == null ? '' : String(source.binary_name),
    cargo_features: normalizeStringList(source.cargo_features),
    node_version: source.node_version == null ? '' : String(source.node_version),
    secret_names: normalizeStringList(source.secret_names),
    container_port: Number.isInteger(containerPort) && containerPort >= 1000 && containerPort <= 65535
      ? containerPort
      : 3000,
    health_check_path: source.health_check_path == null || String(source.health_check_path).trim() === ''
      ? defaultHealthCheckPath(runtime)
      : String(source.health_check_path),
    database: {
      enabled: Boolean(database.enabled),
      engine: databaseEngine,
    },
    mail: {
      enabled: Boolean(mail.enabled),
      mode: mailMode,
      host: mail.host == null ? '' : String(mail.host),
      port: Number.isInteger(mailPort) && mailPort > 0 && mailPort <= 65535 ? mailPort : 25,
      username: mail.username == null ? '' : String(mail.username),
    },
    laravel: {
      run_migrations: Boolean(laravel.run_migrations),
      optimize: laravel.optimize === undefined ? true : Boolean(laravel.optimize),
      storage_link: laravel.storage_link === undefined ? true : Boolean(laravel.storage_link),
      log_level: laravel.log_level == null || String(laravel.log_level).trim() === ''
        ? 'info'
        : String(laravel.log_level),
      cache_store: normalizeLaravelDriver(
        laravel.cache_store,
        LARAVEL_CACHE_STORES,
        'memory',
      ),
      session_driver: normalizeLaravelDriver(
        laravel.session_driver,
        LARAVEL_SESSION_DRIVERS,
        'cookie',
      ),
      queue_connection: normalizeLaravelDriver(
        laravel.queue_connection,
        LARAVEL_QUEUE_CONNECTIONS,
        'sync',
      ),
    },
    enable_tls: source.enable_tls === undefined ? true : Boolean(source.enable_tls),
    force_https: source.force_https === undefined ? true : Boolean(source.force_https),
    create_dns_record: source.create_dns_record === undefined ? true : Boolean(source.create_dns_record),
    environment,
  }
}

function unwrapDeployment(raw: any): Record<string, any> {
  if (!raw || typeof raw !== 'object') return {}
  if (raw.deployment && typeof raw.deployment === 'object') return { ...raw.deployment, ...raw }
  if (raw.detail && typeof raw.detail === 'object') return { ...raw.detail, ...raw }
  return raw
}

function extractPlan(raw: any): Record<string, any> | null {
  const root = unwrapDeployment(raw)
  if (root.plan && typeof root.plan === 'object') return root.plan
  if (root.deployment_plan && typeof root.deployment_plan === 'object') return root.deployment_plan
  if (root.detected_plan && typeof root.detected_plan === 'object') return root.detected_plan
  if (root.configuration?.plan && typeof root.configuration.plan === 'object') return root.configuration.plan
  if ('runtime' in root) return root
  return null
}

function normalizeDetection(input: unknown): DeploymentDetection {
  const source = input && typeof input === 'object' ? input as Record<string, any> : {}
  const alternatives = Array.isArray(source.alternatives)
    ? source.alternatives
        .filter((item) => item && typeof item === 'object' && typeof item.runtime === 'string')
        .map((item) => ({
          runtime: String(item.runtime),
          confidence: typeof item.confidence === 'number' ? item.confidence : undefined,
        }))
    : []

  return {
    confidence: typeof source.confidence === 'number' ? source.confidence : undefined,
    warnings: Array.isArray(source.warnings) ? source.warnings.map((warning) => String(warning)) : [],
    evidence: source.evidence && typeof source.evidence === 'object' ? source.evidence as Record<string, unknown> : {},
    detected_files: Array.isArray(source.detected_files) ? source.detected_files.map((file) => String(file)) : [],
    alternatives,
  }
}

function normalizeDetail(raw: any): DeploymentDetail {
  const root = unwrapDeployment(raw)
  const plan = extractPlan(raw)
  const detectedPlan = root.detected_plan && typeof root.detected_plan === 'object'
    ? normalizePlan(root.detected_plan)
    : null
  const normalizedDetection = normalizeDetection(root.detection)

  return {
    ...root,
    id: root.id,
    ...(plan ? { plan: normalizePlan(plan) } : {}),
    ...(detectedPlan ? { detected_plan: detectedPlan } : {}),
    detection: normalizedDetection,
  }
}

function deploymentStatus(deployment: DeploymentDetail | DeploymentSummary | null): string {
  if (!deployment) return 'unknown'
  return String(deployment.status || 'unknown').toLowerCase()
}

function sourceType(deployment: DeploymentDetail | DeploymentSummary | null): string {
  if (!deployment) return 'archive'
  const source = deployment.source
  if (source && typeof source === 'object') {
    const value = source as Record<string, unknown>
    return String(value.type || value.kind || 'archive').toLowerCase()
  }
  return String(deployment.source_type || source || 'archive').toLowerCase()
}

function sourceLabel(deployment: DeploymentDetail | DeploymentSummary | null): string {
  const type = sourceType(deployment)
  if (type.includes('git')) return 'Git'
  if (type.includes('archive')) return 'Archive'
  return type || 'Unknown'
}

function deploymentRuntime(deployment: DeploymentDetail | DeploymentSummary | null): string {
  if (!deployment) return '—'
  return String(deployment.plan?.runtime || deployment.runtime || '—')
}

function statusLabel(status: string): string {
  const labels: Partial<Record<DeploymentStatus, string>> = {
    review: 'Needs review',
    approved: 'Approved',
    deploying: 'Deploying',
    succeeded: 'Succeeded',
    failed: 'Failed',
    cancelled: 'Cancelled',
  }
  return labels[status as DeploymentStatus] || status.replace(/_/g, ' ').replace(/\b\w/g, (character) => character.toUpperCase())
}

function statusClass(status: string): string {
  if (status === 'approved' || status === 'succeeded') return 'bg-emerald-50 text-emerald-700 border-emerald-200'
  if (status === 'deploying') return 'bg-blue-50 text-blue-700 border-blue-200'
  if (status === 'review') return 'bg-amber-50 text-amber-700 border-amber-200'
  if (status === 'failed') return 'bg-rose-50 text-rose-700 border-rose-200'
  if (status === 'cancelled') return 'bg-slate-50 text-slate-600 border-slate-200'
  return 'bg-slate-50 text-slate-600 border-slate-200'
}

function statusDotClass(status: string): string {
  if (status === 'approved' || status === 'succeeded') return 'bg-emerald-500'
  if (status === 'deploying') return 'bg-blue-500'
  if (status === 'review') return 'bg-amber-500'
  if (status === 'failed') return 'bg-rose-500'
  return 'bg-slate-400'
}

function canDeployStatus(status: string): boolean {
  return status === 'approved' || status === 'failed'
}

function planHashFor(deployment: DeploymentDetail | DeploymentSummary | null): string {
  if (!deployment) return ''
  const hash = deployment.plan_hash || (deployment.approved_plan as Record<string, unknown> | undefined)?.hash
  return hash ? String(hash) : ''
}

function approvedPlanHashFor(deployment: DeploymentDetail | DeploymentSummary | null): string {
  if (!deployment) return ''
  const hash = deployment.approved_plan_hash || (deployment.approved_plan as Record<string, unknown> | undefined)?.hash
  return hash ? String(hash) : ''
}

function shortHash(hash: string): string {
  if (!hash) return '—'
  return hash.length > 16 ? `${hash.slice(0, 10)}…${hash.slice(-5)}` : hash
}

function formatTime(value: unknown): string {
  if (!value) return '—'
  const date = new Date(String(value))
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString()
}

function formatConsoleTime(value: string): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleTimeString([], { hour12: false })
}

function errorText(error: unknown): string {
  if (error instanceof Error) return error.message
  if (typeof error === 'string') return error
  return 'An unexpected error occurred.'
}

function isMaskedValue(value: string): boolean {
  return value === MASKED_SECRET
}

function isSecretEnvironmentName(name: string): boolean {
  return SECRET_ENV_NAME_RE.test(name.trim())
}

function canonicalSecretNames(
  runtime: Runtime,
  databaseEnabled: boolean,
  environment: Record<string, string>,
): string[] {
  const names = new Set(Object.keys(environment).filter(isSecretEnvironmentName))
  if (databaseEnabled) {
    names.add('DB_PASSWORD')
    names.add('DATABASE_URL')
  }
  if (runtime === 'laravel' || runtime === 'laravel-rust') names.add('APP_KEY')
  return Array.from(names).sort()
}

function environmentValues(): Record<string, string> {
  const environment: Record<string, string> = {}
  for (const row of environmentRows.value) {
    const key = row.key.trim()
    if (!key) continue
    environment[key] = row.value
  }
  return environment
}

function removeMaskedEnvironmentRows(names: string[]) {
  const removed = new Set(names)
  environmentRows.value = environmentRows.value.filter((row) => {
    return !(removed.has(row.key.trim()) && isMaskedValue(row.value))
  })
}

function clearIncompatibleMaskedEnvironment(runtime: Runtime, databaseEnabled: boolean) {
  const staleNames: string[] = []
  if (!databaseEnabled) staleNames.push('DB_PASSWORD', 'DATABASE_URL')
  if (runtime !== 'laravel' && runtime !== 'laravel-rust') staleNames.push('APP_KEY')
  removeMaskedEnvironmentRows(staleNames)
}

function environmentInputType(row: EnvironmentRow): 'password' | 'text' {
  return isMaskedValue(row.value) || isSecretEnvironmentName(row.key) ? 'password' : 'text'
}

function formatDetectionValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'boolean') return value ? 'Yes' : 'No'
  if (Array.isArray(value)) {
    const items = value.map((item) => formatDetectionValue(item)).filter((item) => item !== '—')
    return items.length ? items.join(', ') : '—'
  }
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value)
    } catch {
      return String(value)
    }
  }
  return String(value)
}

function formatConfidence(value: number): string {
  const percentage = value >= 0 && value <= 1 ? value * 100 : value
  return `${Math.round(percentage)}%`
}

function setCommandList(key: CommandListKey, event: Event) {
  const input = event.target as HTMLInputElement | HTMLTextAreaElement
  reviewPlan[key] = input.value
    .split(/\r?\n/)
    .map((command) => command.trim())
    .filter(Boolean)
}

function buildPlanPayload(): DeploymentPlan {
  const environment = environmentValues()

  return {
    runtime: reviewPlan.runtime,
    runtime_version: reviewPlan.runtime_version,
    document_root: reviewPlan.document_root,
    build_command: reviewPlan.build_command,
    build_commands: [...reviewPlan.build_commands],
    frontend_build_commands: [...reviewPlan.frontend_build_commands],
    deploy_commands: [...reviewPlan.deploy_commands],
    start_command: reviewPlan.start_command,
    binary_name: reviewPlan.binary_name,
    cargo_features: [...reviewPlan.cargo_features],
    node_version: reviewPlan.node_version,
    secret_names: [...reviewPlan.secret_names],
    container_port: Number(reviewPlan.container_port),
    health_check_path: reviewPlan.health_check_path,
    database: { ...reviewPlan.database },
    mail: { ...reviewPlan.mail },
    laravel: { ...reviewPlan.laravel },
    enable_tls: reviewPlan.enable_tls,
    force_https: reviewPlan.force_https,
    create_dns_record: reviewPlan.create_dns_record,
    environment,
  }
}

function onRuntimeChanged() {
  const runtime = reviewPlan.runtime
  const detected = detectedSourcePlan.value ? normalizePlan(detectedSourcePlan.value) : null
  const detectedIsRust = detected?.runtime === 'rust' || detected?.runtime === 'laravel-rust'
  const sameDetectedRuntime = detected?.runtime === runtime

  if (runtime === 'rust' || runtime === 'laravel-rust') {
    reviewPlan.build_command = ''
    reviewPlan.build_commands = ['cargo build --release']
    reviewPlan.frontend_build_commands = detectedIsRust ? [...detected.frontend_build_commands] : []
    reviewPlan.deploy_commands = runtime === 'laravel-rust' && sameDetectedRuntime
      ? [...detected.deploy_commands]
      : []
    reviewPlan.cargo_features = runtime === 'laravel-rust' && sameDetectedRuntime
      ? [...detected.cargo_features]
      : []
    reviewPlan.node_version = detectedIsRust ? detected.node_version : ''
    reviewPlan.document_root = ''
    reviewPlan.binary_name = detectedIsRust ? detected.binary_name : 'application'
    reviewPlan.runtime_version = detectedIsRust ? detected.runtime_version : 'stable'
    reviewPlan.container_port = runtime === 'laravel-rust'
      ? 3000
      : (detectedIsRust ? detected.container_port : defaultContainerPort(runtime))
    reviewPlan.start_command = sameDetectedRuntime
      ? detected.start_command
      : `/app/bin/${reviewPlan.binary_name.trim()}`
    reviewPlan.health_check_path = runtime === 'laravel-rust'
      ? '/up'
      : (sameDetectedRuntime ? detected.health_check_path : '/')
    reviewPlan.database = sameDetectedRuntime
      ? { ...detected.database }
      : { enabled: false, engine: 'mariadb' }
    // The Laravel options of the plan carry the decisions of the framework.
    // They are taken from the detected source when it is the same runtime.
    reviewPlan.laravel = runtime === 'laravel-rust'
      ? { ...(sameDetectedRuntime ? detected.laravel : defaultPlan().laravel) }
      : { ...defaultPlan().laravel }
    clearIncompatibleMaskedEnvironment(runtime, reviewPlan.database.enabled)
    reviewPlan.secret_names = canonicalSecretNames(
      runtime,
      reviewPlan.database.enabled,
      environmentValues(),
    )
    return
  }

  reviewPlan.build_commands = []
  reviewPlan.frontend_build_commands = []
  reviewPlan.deploy_commands = []
  reviewPlan.binary_name = ''
  reviewPlan.cargo_features = []
  reviewPlan.node_version = ''
  reviewPlan.health_check_path = sameDetectedRuntime ? detected.health_check_path : '/'
  reviewPlan.runtime_version = sameDetectedRuntime ? detected.runtime_version : defaultRuntimeVersion(runtime)
  reviewPlan.container_port = sameDetectedRuntime
    ? detected.container_port
    : defaultContainerPort(runtime)
  reviewPlan.start_command = sameDetectedRuntime ? detected.start_command : defaultStartCommand(runtime)
  reviewPlan.build_command = sameDetectedRuntime
    ? detected.build_command
    : (runtime === 'nodejs'
        ? 'npm run build'
        : (runtime === 'python'
            ? 'pip install .'
            : 'composer install --no-dev --no-interaction --prefer-dist --optimize-autoloader'))
  reviewPlan.document_root = sameDetectedRuntime
    ? detected.document_root
    : ((runtime === 'php' || runtime === 'laravel') ? 'public' : '')
  reviewPlan.database = sameDetectedRuntime
    ? { ...detected.database }
    : { enabled: false, engine: 'mariadb' }
  clearIncompatibleMaskedEnvironment(runtime, reviewPlan.database.enabled)
  reviewPlan.secret_names = canonicalSecretNames(
    runtime,
    reviewPlan.database.enabled,
    environmentValues(),
  )
}

function onTlsChanged() {
  if (!reviewPlan.enable_tls) {
    reviewPlan.force_https = false
    reviewPlan.create_dns_record = false
  }
}

function setCargoFeatures(event: Event) {
  const input = event.target as HTMLInputElement
  reviewPlan.cargo_features = input.value
    .split(',')
    .map((feature) => feature.trim())
    .filter(Boolean)
}

function validateDeploymentCommand(value: string, label: string, required = false): string {
  if (value.length > 1_024) return `${label} is too long.`
  const cleaned = value.trim()
  if (!cleaned) return required ? `${label} is required.` : ''

  if (DEPLOYMENT_COMMAND_META_RE.test(cleaned)) {
    return `${label} must be a simple program and arguments; shell operators are not allowed.`
  }
  if (!DEPLOYMENT_COMMAND_RE.test(cleaned)) {
    return `${label} contains unsupported characters.`
  }
  const firstArgument = cleaned.split(/\s+/)[0]
  if (firstArgument.startsWith('-')) {
    return `${label} may not begin with an option.`
  }
  return ''
}

function validateDeploymentCommandList(commands: string[], label: string): string {
  if (commands.length > 16) return `${label} may contain at most 16 commands.`
  for (const command of commands) {
    if (!command.trim()) return `${label} may not contain empty commands.`
    const error = validateDeploymentCommand(command, label)
    if (error) return error
  }
  return ''
}

function validateDocumentRoot(value: string): string {
  if (value.length > 512) return 'The document root is too long.'
  const raw = value.trim().replace(/\\/g, '/')
  if (!raw) return ''
  if (raw.startsWith('/') || /^[A-Za-z]:\//.test(raw) || raw.includes('\x00')) {
    return 'The document root must be relative to the application source.'
  }
  const parts = raw.split('/').filter((part) => part && part !== '.')
  if (parts.includes('..')) return 'The document root may not contain traversal components.'
  const cleaned = parts.join('/')
  if (cleaned && !DOCUMENT_ROOT_RE.test(cleaned)) {
    return 'The document root contains unsupported characters.'
  }
  return ''
}

function validatePlan(plan: DeploymentPlan): string {
  if (!SUPPORTED_RUNTIMES.includes(plan.runtime)) {
    return 'The selected runtime is not supported by the deployment backend.'
  }
  if (!availableRuntimeOptions.value.length) {
    return 'The detected source does not expose a runtime/framework combination supported by the deployment backend.'
  }
  if (!availableRuntimeOptions.value.includes(plan.runtime)) {
    const detected = detectedSourcePlan.value?.runtime
    return `The ${runtimeLabel(plan.runtime)} runtime/framework combination is not supported for the detected ${detected ? runtimeLabel(normalizeRuntime(detected)) : 'application'} source.`
  }

  if (!plan.runtime_version.trim()) return 'A runtime version is required.'
  if (plan.runtime_version.length > 16 || !RUNTIME_VERSION_PATTERNS[plan.runtime].test(plan.runtime_version)) {
    return `Unsupported ${runtimeLabel(plan.runtime)} version: ${plan.runtime_version}`
  }

  const buildCommandError = validateDeploymentCommand(plan.build_command, 'The build command')
  if (buildCommandError) return buildCommandError
  const startCommandError = validateDeploymentCommand(plan.start_command, 'The start command', true)
  if (startCommandError) return startCommandError
  const buildCommandsError = validateDeploymentCommandList(plan.build_commands, 'The build commands')
  if (buildCommandsError) return buildCommandsError
  const frontendCommandsError = validateDeploymentCommandList(plan.frontend_build_commands, 'The frontend build commands')
  if (frontendCommandsError) return frontendCommandsError
  const deployCommandsError = validateDeploymentCommandList(plan.deploy_commands, 'The deploy commands')
  if (deployCommandsError) return deployCommandsError

  const documentRootError = validateDocumentRoot(plan.document_root)
  if (documentRootError) return documentRootError

  if (!Number.isInteger(plan.container_port) || plan.container_port < 1000 || plan.container_port > 65535) {
    return 'The container port must be an integer between 1000 and 65535.'
  }
  const healthPath = plan.health_check_path.trim()
  if (
    !healthPath.startsWith('/')
    || healthPath.includes('?')
    || healthPath.includes('#')
    || !HEALTH_CHECK_PATH_RE.test(healthPath)
  ) {
    return 'The health check path must be an absolute path without a query or fragment.'
  }
  if (plan.health_check_path.length > 255) return 'The health check path is too long.'

  if (plan.force_https && !plan.enable_tls) {
    return 'Force HTTPS cannot be enabled while TLS is disabled.'
  }
  if (!['mariadb', 'postgresql'].includes(plan.database.engine)) {
    return 'The selected database engine is not supported.'
  }
  if (!['local', 'smtp'].includes(plan.mail.mode)) {
    return 'The selected mail mode is not supported.'
  }
  const smtpHost = plan.mail.host.trim()
  if (plan.mail.host.length > 255 || /[\x00\r\n\t ]/.test(smtpHost)) return 'The SMTP host is invalid.'
  if (smtpHost.includes('://') || smtpHost.includes('@') || smtpHost.includes('/') || smtpHost.includes('\\')) {
    return 'The SMTP host must be a hostname or IP address.'
  }
  if (plan.mail.enabled && plan.mail.mode === 'smtp' && !smtpHost) {
    return 'An SMTP host is required when SMTP relay mode is selected.'
  }
  if (!Number.isInteger(plan.mail.port) || plan.mail.port < 1 || plan.mail.port > 65535) {
    return 'The SMTP port must be an integer between 1 and 65535.'
  }
  if (plan.mail.username.length > 255 || /[\x00\r\n]/.test(plan.mail.username)) {
    return 'The SMTP username is invalid.'
  }

  if (plan.binary_name.length > 128) return 'The binary name is too long.'
  const binaryName = plan.binary_name.trim()
  if (binaryName && !BINARY_NAME_RE.test(binaryName)) {
    return 'The binary name contains unsupported characters.'
  }
  if (plan.cargo_features.length > 64) return 'There may be at most 64 Cargo features.'
  for (const feature of plan.cargo_features) {
    const cleaned = feature.trim()
    if (cleaned && !FEATURE_NAME_RE.test(cleaned)) {
      return `Invalid Cargo feature name: ${cleaned}`
    }
  }
  if (plan.node_version) {
    if (plan.node_version.length > 16 || !NODE_VERSION_RE.test(plan.node_version)) {
      return 'The Node.js version is invalid.'
    }
    const major = Number(plan.node_version.split('.')[0])
    if (![18, 20, 22, 24, 26].includes(major)) {
      return 'The Node.js version is not supported by the deployment image policy.'
    }
  }

  if (plan.secret_names.length > 256) return 'There may be at most 256 deployment secret names.'
  for (const name of plan.secret_names) {
    const cleaned = name.trim()
    if (cleaned && !ENV_NAME_RE.test(cleaned)) {
      return `Invalid deployment secret name: ${cleaned}`
    }
  }

  const environmentEntries = Object.entries(plan.environment)
  if (environmentEntries.length > 256) return 'There may be at most 256 environment variables.'
  for (const [key, value] of environmentEntries) {
    if (!ENV_NAME_RE.test(key)) return `Invalid environment variable name: ${key}`
    if (RESERVED_ENV_NAMES.has(key)) {
      return `Environment variable ${key} is reserved by the deployment runtime.`
    }
    if (value.includes('\x00') || value.includes('\r') || value.includes('\n')) {
      return `Invalid environment value for ${key}.`
    }
    if (value.length > 65_536) return `Environment value for ${key} is too long.`
    if (!isSecretEnvironmentName(key) && value === MASKED_SECRET) {
      return `Environment variable ${key} cannot use the secret mask sentinel.`
    }
  }

  if (plan.runtime === 'rust' || plan.runtime === 'laravel-rust') {
    const detectedRustPlan = detectedSourcePlan.value
    if (detectedRustPlan) {
      const detectedBinary = detectedRustPlan.binary_name?.trim() || ''
      const detectedVersion = detectedRustPlan.runtime_version || ''
      if (binaryName !== detectedBinary) {
        return 'The Rust binary name must match the value derived from the source manifest.'
      }
      if (plan.runtime_version !== detectedVersion) {
        return 'The Rust toolchain must match the value derived from the source manifest.'
      }
      if (plan.runtime === 'laravel-rust') {
        const detectedFeatures = [...(detectedRustPlan.cargo_features || [])].map((feature) => feature.trim()).sort()
        const approvedFeatures = [...plan.cargo_features].map((feature) => feature.trim()).sort()
        if (detectedFeatures.join('\0') !== approvedFeatures.join('\0')) {
          return 'The Laravel Rust Cargo features must match the features derived from the source manifest.'
        }
      }
    }
    if (plan.build_command.trim()) {
      return 'Rust plans must use the ordered Cargo build command instead of the single build command.'
    }
    if (plan.build_commands.length !== 1) {
      return 'A Rust plan requires exactly one cargo build --release command.'
    }
    const cargoTokens = plan.build_commands[0].trim().split(/\s+/)
    if (
      cargoTokens.length !== 3
      || cargoTokens[0] !== 'cargo'
      || cargoTokens[1] !== 'build'
      || cargoTokens[2] !== '--release'
    ) {
      return 'The Rust build command must be exactly cargo build --release.'
    }
    if (!binaryName) return 'A Rust binary name is required.'
    // The backend keeps frontend commands in an ordered list which is always
    // executed before the fixed Cargo release build. Flattening them into the
    // Cargo command list would change that build ordering and bypass policy.
    if (plan.frontend_build_commands.length && !plan.node_version.trim()) {
      return 'A Node.js version is required for the Rust frontend stage.'
    }
  }
  if (plan.runtime === 'laravel-rust') {
    // The Laravel Rust runtime contract fixes the listener port and the
    // health endpoint. The backend rejects other values.
    if (plan.container_port !== 3000) {
      return 'Laravel Rust must listen on container port 3000.'
    }
    if (healthPath !== '/up') {
      return 'Laravel Rust must use the /up health check path.'
    }
    if (plan.runtime_version !== 'stable') {
      const versionParts = plan.runtime_version.split('.').map(Number)
      const minimum = [1, 99]
      const isOlder = versionParts.length < minimum.length
        || versionParts.slice(0, minimum.length).some((part, index) => part < minimum[index])
      if (isOlder) return 'Laravel Rust requires Rust 1.99 or later.'
    }
    if (plan.database.enabled) {
      const feature = plan.database.engine === 'mariadb' ? 'database-mysql' : 'database-postgres'
      if (!plan.cargo_features.map((item) => item.trim()).includes(feature)) {
        return `Laravel Rust requires the ${feature} Cargo feature for the selected database.`
      }
    }
  }
  return ''
}

function environmentToRows(environment: Record<string, string>): EnvironmentRow[] {
  return Object.entries(environment).map(([key, value]) => ({
    id: ++environmentRowId,
    key,
    value,
    secret: isSecretEnvironmentName(key),
  }))
}

function onEnvironmentKeyChanged(row: EnvironmentRow) {
  const nextSecret = isSecretEnvironmentName(row.key)
  if (nextSecret !== row.secret) {
    // Never carry a value across a secrecy-classification change. This keeps
    // a newly renamed secret from being stored as plaintext and prevents a
    // plaintext value from being reinterpreted as an encrypted secret.
    row.value = ''
  }
  row.secret = nextSecret
}

function addEnvironmentRow() {
  environmentRows.value.push({ id: ++environmentRowId, key: '', value: '', secret: false })
}

function removeEnvironmentRow(id: number) {
  environmentRows.value = environmentRows.value.filter((row) => row.id !== id)
}

function applyReviewDetail(raw: any) {
  const normalized = normalizeDetail(raw)
  const previous = reviewDetail.value
  reviewDetail.value = {
    ...(previous || {}),
    ...normalized,
    id: normalized.id ?? previous?.id,
  } as DeploymentDetail

  const plan = extractPlan(raw)
  if (plan) {
    const normalizedPlan = normalizePlan(plan)
    Object.assign(reviewPlan, normalizedPlan)
    environmentRows.value = environmentToRows(normalizedPlan.environment)
  } else if (!previous?.plan) {
    Object.assign(reviewPlan, defaultPlan())
    environmentRows.value = []
  }

  // A route that is published under a server address or on a port of its own
  // cannot receive a certificate, so the plan never asks for one.
  if (!routeSupportsTls.value) {
    reviewPlan.enable_tls = false
    reviewPlan.force_https = false
  }

  savedPlanSnapshot.value = JSON.stringify(buildPlanPayload())
}

async function loadDeployments() {
  if (!canRead.value) return
  isLoading.value = true
  try {
    const response = await apiFetch<any>('/deployments')
    const items = Array.isArray(response) ? response : (response?.items || response?.deployments || [])
    deployments.value = items.map((item: any) => normalizeDetail(item) as DeploymentSummary)
    lastLoadedAt.value = new Date().toISOString()
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    isLoading.value = false
  }
}

async function refreshDeployments() {
  await loadDeployments()
}

function resetCredentialDraft() {
  editingCredentialId.value = null
  credentialDraft.name = ''
  credentialDraft.kind = 'pat'
  credentialDraft.scope = ''
  credentialDraft.secret = ''
  credentialDraft.private_key = ''
  credentialDraft.known_hosts = ''
  credentialError.value = ''
  showCredentialForm.value = false
}

function toggleCredentialForm() {
  if (!canWrite.value) return
  if (showCredentialForm.value) {
    resetCredentialDraft()
    return
  }
  resetCredentialDraft()
  showCredentialForm.value = true
}

function resetNewDeploymentForm() {
  newDeploymentError.value = ''
  archiveFile.value = null
  archiveForm.name = ''
  archiveForm.domain = ''
  archiveForm.route_kind = 'domain'
  archiveForm.bind_port = 8080
  gitForm.name = ''
  gitForm.domain = ''
  gitForm.route_kind = 'domain'
  gitForm.bind_port = 8080
  gitForm.repository_url = ''
  gitForm.branch = ''
  gitForm.credential_id = null
}

function openNewDeployment() {
  if (!canWrite.value) return
  credentialManagerOnly.value = false
  resetNewDeploymentForm()
  resetCredentialDraft()
  showNewModal.value = true
  loadCredentials()
}

function openCredentialManager() {
  if (!canRead.value) return
  credentialManagerOnly.value = true
  newDeploymentTab.value = 'git'
  resetNewDeploymentForm()
  resetCredentialDraft()
  showNewModal.value = true
  loadCredentials()
}

function closeNewDeployment() {
  if (isCreating.value) return
  showNewModal.value = false
  credentialManagerOnly.value = false
  newDeploymentError.value = ''
  resetCredentialDraft()
}

function onArchiveSelected(event: Event) {
  const input = event.target as HTMLInputElement
  archiveFile.value = input.files?.[0] || null
}

const IP_ADDRESS_RE = /^(?:[0-9]{1,3}\.){3}[0-9]{1,3}$|^[0-9A-Fa-f:]+$/

function routeInputError(
  routeKind: 'domain' | 'domain_port' | 'ip_port',
  host: string,
  port: number,
): string {
  // Validate the route of a new deployment in the browser.
  const value = String(host || '').trim()
  if (!value) {
    return routeKind === 'ip_port'
      ? 'The server address is required.'
      : 'Application name and domain are required.'
  }
  if (routeKind === 'ip_port') {
    if (!IP_ADDRESS_RE.test(value)) {
      return 'Enter a valid IPv4 or IPv6 address of the node.'
    }
    if (!Number.isInteger(Number(port)) || Number(port) < 1024 || Number(port) > 65535) {
      return 'The port must be an integer between 1024 and 65535.'
    }
    return ''
  }
  if (value.includes(':')) {
    return 'A domain name cannot carry a port. Use the port field instead.'
  }
  if (routeKind === 'domain_port') {
    if (!Number.isInteger(Number(port)) || Number(port) < 1024 || Number(port) > 65535) {
      return 'The port must be an integer between 1024 and 65535.'
    }
  }
  return ''
}

// The binding type and the port of a new deployment are derived from the
// route the operator chose.  A name on a port of its own is a name based
// route with a port; only the address of the node changes the kind.
function routeBinding(routeKind: 'domain' | 'domain_port' | 'ip_port', port: number): { binding_type: 'domain' | 'ip_port'; bind_port?: number } {
  if (routeKind === 'ip_port') {
    return { binding_type: 'ip_port', bind_port: Number(port) }
  }
  if (routeKind === 'domain_port') {
    return { binding_type: 'domain', bind_port: Number(port) }
  }
  return { binding_type: 'domain' }
}

function deploymentRoute(deployment: DeploymentDetail | DeploymentSummary | null): string {
  if (!deployment) return ''
  const route = String((deployment as Record<string, unknown>).route || '').trim()
  if (route) return route
  const domain = String(deployment.domain || '').trim()
  const port = Number((deployment as Record<string, unknown>).bind_port || 0)
  if (!port) return domain
  // An IPv6 literal is written in brackets, so the port can be told apart
  // from the last group of the address.
  if (domain.includes(':')) return `[${domain}]:${port}`
  return `${domain}:${port}`
}

// The public address of a deployment that is published.  The panel only
// offers the link when the deployment owns a route, so the operator never
// clicks a link that cannot work.
function deploymentUrl(deployment: DeploymentDetail | DeploymentSummary | null): string {
  if (!deployment) return ''
  const url = String((deployment as Record<string, unknown>).url || '').trim()
  if (url) return url
  const route = deploymentRoute(deployment)
  if (!route) return ''
  if (route.startsWith('http://') || route.startsWith('https://')) return route
  return `http://${route}`
}

function deploymentBindingType(deployment: DeploymentDetail | DeploymentSummary | null): string {
  if (!deployment) return 'domain'
  const value = String((deployment as Record<string, unknown>).binding_type || '').trim()
  return value || 'domain'
}

// The kind of the route as the operator reads it: a name on the standard
// web ports, a name on a port of its own, or the address of the node on a
// port of its own.
function deploymentRouteKind(deployment: DeploymentDetail | DeploymentSummary | null): 'domain' | 'domain_port' | 'ip_port' {
  if (!deployment) return 'domain'
  if (deploymentBindingType(deployment) === 'ip_port') return 'ip_port'
  const port = Number((deployment as Record<string, unknown>).bind_port || 0)
  return port ? 'domain_port' : 'domain'
}

async function createArchiveDeployment() {
  newDeploymentError.value = ''
  const routeError = routeInputError(archiveForm.route_kind, archiveForm.domain, archiveForm.bind_port)
  if (!archiveForm.name.trim() || routeError) {
    newDeploymentError.value = routeError || 'Application name and domain are required.'
    return
  }
  if (!archiveFile.value) {
    newDeploymentError.value = 'Choose an application archive to upload.'
    return
  }

  isCreating.value = true
  try {
    const binding = routeBinding(archiveForm.route_kind, archiveForm.bind_port)
    const body = new FormData()
    body.append('file', archiveFile.value, archiveFile.value.name)
    body.append('name', archiveForm.name.trim())
    body.append('domain', archiveForm.domain.trim())
    body.append('binding_type', binding.binding_type)
    if (binding.bind_port) {
      body.append('bind_port', String(binding.bind_port))
    }
    const response = await apiFetch('/deployments/archive', { method: 'POST', body })
    await handleDeploymentCreated(response)
  } catch (error) {
    newDeploymentError.value = errorText(error)
  } finally {
    isCreating.value = false
  }
}

async function createGitDeployment() {
  newDeploymentError.value = ''
  const routeError = routeInputError(gitForm.route_kind, gitForm.domain, gitForm.bind_port)
  if (!gitForm.name.trim() || routeError || !gitForm.repository_url.trim()) {
    newDeploymentError.value = routeError
      || 'Application name, domain, and repository URL are required.'
    return
  }

  isCreating.value = true
  try {
    const binding = routeBinding(gitForm.route_kind, gitForm.bind_port)
    const body: Record<string, unknown> = {
      name: gitForm.name.trim(),
      domain: gitForm.domain.trim(),
      binding_type: binding.binding_type,
      repository_url: gitForm.repository_url.trim(),
    }
    if (binding.bind_port) body.bind_port = binding.bind_port
    if (gitForm.branch.trim()) body.branch = gitForm.branch.trim()
    if (gitForm.credential_id !== null) body.credential_id = gitForm.credential_id

    const response = await apiFetch('/deployments/git', { method: 'POST', body: body as any })
    await handleDeploymentCreated(response)
  } catch (error) {
    newDeploymentError.value = errorText(error)
  } finally {
    isCreating.value = false
  }
}

async function handleDeploymentCreated(response: any) {
  showNewModal.value = false
  credentialManagerOnly.value = false
  reviewError.value = ''
  approvalConfirmed.value = false
  applyReviewDetail(response)
  showReviewModal.value = true
  notice.value = 'Deployment settings were detected. Review and approve the plan to continue.'
  await Promise.all([loadDeployments(), loadCredentials()])
}

async function openReview(deployment: DeploymentSummary) {
  if (!canRead.value) return
  reviewError.value = ''
  openingDetailId.value = deployment.id
  try {
    const response = await apiFetch(`/deployments/${encodeURIComponent(String(deployment.id))}`)
    approvalConfirmed.value = false
    applyReviewDetail(response)
    showReviewModal.value = true
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    openingDetailId.value = null
  }
}

function closeReviewModal() {
  if (isDeploying.value) return
  showReviewModal.value = false
  reviewError.value = ''
}

async function openSourceFiles(deployment: DeploymentSummary) {
  if (!canRead.value) return
  globalError.value = ''
  openingSourceId.value = deployment.id
  try {
    const id = encodeURIComponent(String(deployment.id))
    let source = await apiFetch<any>(`/deployments/${id}/source`)
    if (!source?.published) {
      // The source of an older deployment still lives in the workspace of
      // the panel; it is published below the web root on the first request.
      source = await apiFetch<any>(`/deployments/${id}/publish-source`, { method: 'POST' })
    }
    const path = String(source?.path || '').trim()
    if (!path) throw new Error('The source of the deployment has no directory.')
    await navigateTo({ path: '/files', query: { path } })
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    openingSourceId.value = null
  }
}

function routeKindLabel(kind: 'domain' | 'domain_port' | 'ip_port'): string {
  if (kind === 'ip_port') return 'server address and port'
  if (kind === 'domain_port') return 'domain name and port'
  return 'domain name'
}

function startRouteEdit() {
  if (!reviewDetail.value) return
  routeForm.route_kind = deploymentRouteKind(reviewDetail.value)
  routeForm.domain = String(reviewDetail.value.domain || '')
  routeForm.bind_port = Number((reviewDetail.value as Record<string, unknown>).bind_port || 8080)
  editingRoute.value = true
}

async function saveRoute() {
  if (!reviewDetail.value || !canWrite.value) return
  reviewError.value = ''
  const routeError = routeInputError(routeForm.route_kind, routeForm.domain, routeForm.bind_port)
  if (routeError) {
    reviewError.value = routeError
    return
  }
  if (!planHash.value) {
    reviewError.value = 'Reload the deployment before saving because its plan hash is unavailable.'
    return
  }
  savingRoute.value = true
  try {
    const binding = routeBinding(routeForm.route_kind, routeForm.bind_port)
    const response = await apiFetch(`/deployments/${encodeURIComponent(String(reviewDetail.value.id))}/route`, {
      method: 'PUT',
      body: {
        domain: routeForm.domain.trim(),
        binding_type: binding.binding_type,
        ...(binding.bind_port ? { bind_port: binding.bind_port } : {}),
        expected_plan_hash: planHash.value,
      } as any,
    })
    editingRoute.value = false
    approvalConfirmed.value = false
    applyReviewDetail(response)
    notice.value = 'The route was changed. Approve the plan again to publish the release under it.'
    await loadDeployments()
  } catch (error) {
    reviewError.value = errorText(error)
  } finally {
    savingRoute.value = false
  }
}

async function savePlan() {
  if (!reviewDetail.value || !canWrite.value) return
  reviewError.value = ''
  const payload = buildPlanPayload()
  const validationError = validatePlan(payload)
  if (validationError) {
    reviewError.value = validationError
    return
  }
  if (!planHash.value) {
    reviewError.value = 'Reload the deployment before saving because its plan hash is unavailable.'
    return
  }
  savingPlan.value = true
  try {
    const body: Record<string, unknown> = {
      plan: payload,
      expected_plan_hash: planHash.value,
    }
    const response = await apiFetch(`/deployments/${encodeURIComponent(String(reviewDetail.value.id))}/plan`, {
      method: 'PUT',
      body: body as any,
    })
    approvalConfirmed.value = false
    applyReviewDetail(response)
    notice.value = 'Deployment plan saved.'
    await loadDeployments()
  } catch (error) {
    reviewError.value = errorText(error)
  } finally {
    savingPlan.value = false
  }
}

async function approvePlan() {
  if (!reviewDetail.value || !canWrite.value) return
  reviewError.value = ''
  if (!canApprovePlan.value) {
    reviewError.value = 'Only a deployment in review can be approved.'
    return
  }
  if (!approvalConfirmed.value) {
    reviewError.value = 'Confirm that you have reviewed the plan before approving it.'
    return
  }
  if (planDirty.value) {
    reviewError.value = 'Save the plan changes before approving the deployment.'
    return
  }
  if (!planHash.value) {
    reviewError.value = 'The deployment plan does not have a plan hash to approve.'
    return
  }

  approvingPlan.value = true
  try {
    const response = await apiFetch(`/deployments/${encodeURIComponent(String(reviewDetail.value.id))}/approve`, {
      method: 'POST',
      body: {
        confirm: true,
        plan_hash: planHash.value,
      } as any,
    })
    approvalConfirmed.value = false
    applyReviewDetail(response)
    notice.value = 'Deployment plan approved. It is ready to deploy.'
    await loadDeployments()
  } catch (error) {
    reviewError.value = errorText(error)
  } finally {
    approvingPlan.value = false
  }
}

async function deployDeployment(deployment: DeploymentDetail | DeploymentSummary | null) {
  if (!deployment || !canWrite.value) return
  if (stream.isRunning.value || stream.cancellationPending.value) {
    globalError.value = 'A deployment is already active or is still being cancelled. Wait for its backend-confirmed status before starting another deployment.'
    return
  }
  const status = deploymentStatus(deployment)
  if (!canDeployStatus(status)) {
    globalError.value = 'This deployment is not approved and cannot be deployed.'
    return
  }
  const hash = approvedPlanHashFor(deployment)
  if (!hash) {
    globalError.value = 'This deployment does not have an approved plan hash.'
    return
  }

  isDeploying.value = true
  activeDeploymentId.value = deployment.id
  stream.reset()
  consoleMode.value = 'live'
  showConsole.value = true
  liveConsoleTitle.value = `${deployment.name || `Deployment ${deployment.id}`} — Live Log`
  liveConsoleSubtitle.value = `Deployment #${deployment.id} · Plan ${shortHash(hash)}`
  consoleTitle.value = liveConsoleTitle.value
  consoleSubtitle.value = liveConsoleSubtitle.value
  logsLoading.value = false

  try {
    await stream.start(deployment.id, hash)
  } finally {
    isDeploying.value = false
    if (!stream.cancellationPending.value) activeDeploymentId.value = null
    await loadDeployments()
    if (reviewDetail.value?.id === deployment.id) {
      try {
        const refreshed = await apiFetch(`/deployments/${encodeURIComponent(String(deployment.id))}`)
        applyReviewDetail(refreshed)
      } catch {
        // The live stream and history refresh still provide useful feedback.
      }
    }
  }
}

async function openHistoricalLogs(deployment: DeploymentSummary) {
  if (!canRead.value) return
  showConsole.value = true
  logsLoading.value = true
  consoleMode.value = 'historical'
  historicalConsoleLines.value = []
  consoleTitle.value = `${deployment.name || `Deployment ${deployment.id}`} — Logs`
  consoleSubtitle.value = `Deployment #${deployment.id} · Stored deployment output`
  try {
    const response = await apiFetch<DeploymentLogEntry[]>(`/deployments/${encodeURIComponent(String(deployment.id))}/logs`)
    const entries = [...(response || [])].sort((left, right) => Number(left.sequence || 0) - Number(right.sequence || 0))
    const lines: DeploymentConsoleLine[] = entries.map((entry) => ({
      text: entry.message,
      stream: consoleStream(entry.stream),
      timestamp: entry.created_at || new Date().toISOString(),
    }))
    historicalConsoleLines.value = lines
  } catch (error) {
    historicalConsoleLines.value = [{
      text: `[ERROR] ${errorText(error)}`,
      stream: 'stderr',
      timestamp: new Date().toISOString(),
    }]
  } finally {
    logsLoading.value = false
  }
}

function returnToLiveConsole() {
  consoleMode.value = 'live'
  consoleTitle.value = liveConsoleTitle.value
  consoleSubtitle.value = liveConsoleSubtitle.value
  logsLoading.value = false
  showConsole.value = true
}

function isTerminalDeploymentStatus(status: string): status is DeploymentTerminalStatus {
  return TERMINAL_DEPLOYMENT_STATUSES.includes(status as DeploymentTerminalStatus)
}

function updateDeploymentInHistory(detail: DeploymentDetail) {
  const index = deployments.value.findIndex((deployment) => String(deployment.id) === String(detail.id))
  if (index === -1) return
  deployments.value[index] = {
    ...deployments.value[index],
    ...detail,
  } as DeploymentSummary
}

async function confirmCancelledDeployment(deploymentId: DeploymentId) {
  while (true) {
    try {
      const response = await apiFetch(`/deployments/${encodeURIComponent(String(deploymentId))}`)
      const detail = normalizeDetail(response)
      const status = deploymentStatus(detail)
      globalError.value = ''

      if (isTerminalDeploymentStatus(status)) {
        // Only a status read back from the API is published. The abort request
        // merely asks the backend to cancel and run compensating cleanup.
        stream.confirmBackendStatus(status)
        stream.appendLine(`Backend confirmed the deployment status: ${statusLabel(status)}.`, 'system')
        updateDeploymentInHistory(detail)
        if (reviewDetail.value?.id === deploymentId) applyReviewDetail(detail)
        activeDeploymentId.value = null
        globalError.value = ''
        notice.value = status === 'cancelled'
          ? 'Deployment cancellation confirmed by the backend.'
          : `Deployment finished with backend status: ${statusLabel(status)}.`
        await loadDeployments()
        return
      }
    } catch (error) {
      // A transient read failure must not turn into a guessed terminal state.
      // Keep polling until the backend can confirm the committed result.
      globalError.value = `Cancellation is waiting for backend confirmation: ${errorText(error)}`
    }

    await new Promise((resolve) => setTimeout(resolve, CANCELLATION_POLL_INTERVAL_MS))
  }
}

async function cancelDeploymentStream() {
  if (!stream.isRunning.value) return
  const deploymentId = activeDeploymentId.value
  if (!window.confirm('Cancel this deployment and run compensating cleanup?')) return

  stream.stop()
  if (deploymentId === null) return
  await confirmCancelledDeployment(deploymentId)
}

function consoleStream(value: string): DeploymentLogStream {
  if (value === 'stderr' || value === 'error') return 'stderr'
  if (value === 'system') return 'system'
  return 'stdout'
}

async function deleteDeployment(deployment: DeploymentSummary) {
  if (!canDelete.value) return
  if (deploymentStatus(deployment) === 'deploying') {
    globalError.value = 'A running deployment cannot be deleted.'
    return
  }
  if (!window.confirm(`Delete deployment “${deployment.name || deployment.domain || deployment.id}”? The release containers, named volumes, and the built image are removed. The managed database is retained.`)) return
  try {
    await apiFetch(`/deployments/${encodeURIComponent(String(deployment.id))}`, { method: 'DELETE' })
    if (reviewDetail.value?.id === deployment.id) showReviewModal.value = false
    notice.value = 'Deployment deleted.'
    await loadDeployments()
  } catch (error) {
    // A failed teardown keeps the tracking record so the cleanup can be
    // retried; refresh the list so the pending state is visible.
    globalError.value = errorText(error)
    await loadDeployments()
  }
}

async function loadCredentials() {
  if (!canRead.value) return
  credentialsLoading.value = true
  try {
    const response = await apiFetch<any>('/deployments/credentials')
    const items = Array.isArray(response) ? response : (response?.items || response?.credentials || [])
    credentials.value = items as DeploymentCredential[]
  } catch (error) {
    credentialError.value = errorText(error)
  } finally {
    credentialsLoading.value = false
  }
}

async function createCredential() {
  if (!canWrite.value) return
  credentialError.value = ''
  if (!credentialDraft.name.trim() || !credentialDraft.scope.trim()) {
    credentialError.value = 'Credential name and scope are required.'
    return
  }
  if (credentialDraft.kind === 'pat' && !credentialDraft.secret.trim()) {
    credentialError.value = 'Enter the personal access token.'
    return
  }
  if (credentialDraft.kind === 'ssh_key' && !credentialDraft.private_key.trim()) {
    credentialError.value = 'Enter the SSH private key.'
    return
  }
  if (credentialDraft.kind === 'ssh_key' && !credentialDraft.known_hosts.trim()) {
    credentialError.value = 'Enter a pinned known-hosts entry for SSH credentials.'
    return
  }

  credentialSaving.value = true
  try {
    const body: Record<string, unknown> = {
      name: credentialDraft.name.trim(),
      kind: credentialDraft.kind,
      scope: credentialDraft.scope.trim(),
    }
    if (credentialDraft.kind === 'pat') body.secret = credentialDraft.secret
    if (credentialDraft.kind === 'ssh_key') {
      body.private_key = credentialDraft.private_key
      body.known_hosts = credentialDraft.known_hosts.trim()
    }

    await apiFetch('/deployments/credentials', { method: 'POST', body: body as any })
    resetCredentialDraft()
    await loadCredentials()
  } catch (error) {
    credentialError.value = errorText(error)
  } finally {
    credentialSaving.value = false
  }
}

async function rotateCredential(credential?: DeploymentCredential) {
  if (!canWrite.value) return

  if (credential) {
    resetCredentialDraft()
    editingCredentialId.value = credential.id
    credentialDraft.name = credential.name
    credentialDraft.kind = credential.kind
    credentialDraft.scope = credential.scope
    showCredentialForm.value = true
    return
  }

  const credentialId = editingCredentialId.value
  if (credentialId === null) return
  credentialError.value = ''
  if (!credentialDraft.name.trim() || !credentialDraft.scope.trim()) {
    credentialError.value = 'Credential name and scope are required.'
    return
  }
  if (credentialDraft.kind === 'pat' && !credentialDraft.secret.trim()) {
    credentialError.value = 'Enter the replacement personal access token.'
    return
  }
  if (credentialDraft.kind === 'ssh_key' && !credentialDraft.private_key.trim()) {
    credentialError.value = 'Enter the replacement SSH private key.'
    return
  }

  credentialSaving.value = true
  try {
    // The update endpoint rotates the credential material in place. Its kind
    // is immutable, and omitted SSH known_hosts data preserves the existing
    // pinned entry.
    const body: Record<string, unknown> = {
      name: credentialDraft.name.trim(),
      scope: credentialDraft.scope.trim(),
    }
    if (credentialDraft.kind === 'pat') body.secret = credentialDraft.secret
    if (credentialDraft.kind === 'ssh_key') {
      body.private_key = credentialDraft.private_key
      if (credentialDraft.known_hosts.trim()) {
        body.known_hosts = credentialDraft.known_hosts.trim()
      }
    }

    await apiFetch(`/deployments/credentials/${encodeURIComponent(String(credentialId))}`, {
      method: 'PUT',
      body: body as any,
    })
    resetCredentialDraft()
    await loadCredentials()
  } catch (error) {
    credentialError.value = errorText(error)
  } finally {
    credentialSaving.value = false
  }
}

async function deleteCredential(credential: DeploymentCredential) {
  if (!canDelete.value) return
  if (!window.confirm(`Delete credential “${credential.name}”?`)) return
  credentialBusyId.value = credential.id
  credentialError.value = ''
  try {
    await apiFetch(`/deployments/credentials/${encodeURIComponent(String(credential.id))}`, { method: 'DELETE' })
    if (gitForm.credential_id === credential.id) gitForm.credential_id = null
    await loadCredentials()
  } catch (error) {
    credentialError.value = errorText(error)
  } finally {
    credentialBusyId.value = null
  }
}

watch(displayedConsoleLines, async () => {
  await nextTick()
  if (consoleElement.value) {
    consoleElement.value.scrollTop = consoleElement.value.scrollHeight
  }
}, { deep: true })

watch(canRead, (allowed, wasAllowed) => {
  if (allowed && !wasAllowed) {
    loadDeployments()
    loadCredentials()
  }
})

onMounted(() => {
  if (canRead.value) {
    loadDeployments()
    loadCredentials()
  }
})
</script>
