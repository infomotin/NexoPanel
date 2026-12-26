<template>
  <div class="p-6 max-w-2xl mx-auto">
    <!-- Global Banners -->
    <div v-if="globalError" class="flex items-start gap-2 rounded border border-rose-200 bg-rose-50 px-3 py-2 text-rose-800 mb-6">
      <span class="flex-1 whitespace-pre-line">{{ globalError }}</span>
      <button class="text-rose-600 hover:text-rose-900" title="Dismiss error" @click="globalError = ''">✕</button>
    </div>
    <div v-if="notice" class="flex items-start gap-2 rounded border border-emerald-200 bg-emerald-50 px-3 py-2 text-emerald-800 mb-6">
      <span class="flex-1">{{ notice }}</span>
      <button class="text-emerald-600 hover:text-emerald-900" title="Dismiss notice" @click="notice = ''">✕</button>
    </div>

    <!-- Subdomain Management Section -->
    <div class="mb-6">
      <h2 class="text-xl font-semibold mb-4">Add Subdomain</h2>
      <div class="mb-4">
        <label class="block text-sm font-medium mb-1" for="subdomain">Subdomain Prefix</label>
        <input
          id="subdomain"
          v-model="subdomainPrefix"
          @blur="validateSubdomain"
          class="w-full px-3 py-2 border rounded focus:outline-none focus:border-blue-500"
          placeholder="e.g., 'sub' for 'sub.example.com'"
        />
        <p v-if="subdomainError" class="text-red-500 text-sm mt-1">{{ subdomainError }}</p>
      </div>
      <div class="mb-4">
        <label class="flex items-center">
          <input
            type="checkbox"
            v-model="autoDns"
            class="mr-2"
          />
          <span>Automatically create DNS records</span>
        </label>
      </div>
      <div class="mb-4">
        <label class="block text-sm font-medium mb-1">SSL Certificate</label>
        <div class="flex items-center">
          <span class="mr-3">{{ sslStatus }}</span>
          <button
            @click="requestCertificate"
            :disabled="sslRequesting"
            class="px-4 py-2 bg-blue-600 text-white rounded hover:bg-blue-700 disabled:opacity-50"
          >
            {{ sslRequesting ? 'Requesting...' : 'Request Certificate' }}
          </button>
        </div>
      </div>
      <button
        @click="addSubdomain"
        :disabled="!isFormValid"
        class="px-6 py-3 bg-green-600 text-white rounded hover:bg-green-700 disabled:opacity-50"
      >
        Add Subdomain
      </button>
    </div>

    <!-- Existing Tabs and Content -->
    <div class="flex items-center gap-6 border-b border-slate-200 bg-white px-4 py-2 text-xs font-medium overflow-x-auto">
      <button
        v-for="tab in projectTabs"
        :key="tab.id"
        @click="activeProjectTab = tab.id"
        :class="activeProjectTab === tab.id ? 'text-emerald-600 font-semibold border-b-2 border-emerald-600' : 'text-slate-600 hover:text-slate-900 border-b-2 border-transparent'"
        class="pb-2 whitespace-nowrap transition-colors"
      >
        {{ tab.label }}
      </button>
    </div>

    <!-- Rest of the existing content... -->
  </div>
</template>

<!-- Keep the existing script and other sections -->
<script setup lang="ts">
// Existing script content...
</script>

    <!-- Banners -->
    <div v-if="globalError" class="flex items-start gap-2 rounded border border-rose-200 bg-rose-50 px-3 py-2 text-rose-800">
      <span class="flex-1 whitespace-pre-line">{{ globalError }}</span>
      <button class="text-rose-600 hover:text-rose-900" title="Dismiss error" @click="globalError = ''">✕</button>
    </div>
    <div v-if="notice" class="flex items-start gap-2 rounded border border-emerald-200 bg-emerald-50 px-3 py-2 text-emerald-800">
      <span class="flex-1">{{ notice }}</span>
      <button class="text-emerald-600 hover:text-emerald-900" title="Dismiss notice" @click="notice = ''">✕</button>
    </div>

    <!-- Tabs -->
    <div class="flex items-center gap-6 border-b border-slate-200 bg-white px-4 py-2 text-xs font-medium overflow-x-auto">
      <button
        v-for="tab in projectTabs"
        :key="tab.id"
        @click="activeProjectTab = tab.id"
        :class="activeProjectTab === tab.id ? 'text-emerald-600 font-semibold border-b-2 border-emerald-600' : 'text-slate-600 hover:text-slate-900 border-b-2 border-transparent'"
        class="pb-2 whitespace-nowrap transition-colors"
      >
        {{ tab.label }}
      </button>
    </div>

    <!-- Toolbar -->
    <div class="np-card p-2.5 flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <button v-if="auth.can('websites:write')" @click="openAddModal" class="np-btn-primary">Create site</button>
        <NuxtLink
          v-if="auth.can('deployments:write')"
          to="/deployments"
          class="np-btn-secondary flex items-center gap-1.5"
          title="Upload or clone a Laravel, Rust, Node.js, Python or PHP application"
        >
          <span aria-hidden="true">🚀</span>
          <span>Deploy an application</span>
        </NuxtLink>
        <button @click="reloadNginx" class="np-btn-secondary flex items-center gap-1.5">
          <span class="w-2 h-2 rounded-full bg-emerald-500 animate-pulse"></span>
          <span>Nginx Reload ▶</span>
        </button>
      </div>

      <div class="flex items-center gap-2">
        <input v-model="searchQuery" placeholder="Domain, alias or slug..." class="np-input w-64" />
      </div>
    </div>

    <!-- Sites -->
    <div class="np-card overflow-hidden">
      <div class="overflow-x-auto">
        <table class="np-table">
          <thead>
            <tr>
              <th>Domain</th>
              <th>Runtime</th>
              <th>Mount</th>
              <th>SSL</th>
              <th>Database</th>
              <th>Health</th>
              <th class="text-right">Actions</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="site in filteredSites" :key="site.id" class="hover:bg-slate-50/80">
              <td>
                <div class="flex items-center gap-2">
                  <span class="w-5 h-5 rounded bg-emerald-100 text-emerald-700 flex items-center justify-center text-[10px] font-bold shrink-0">N</span>
                  <div>
                    <a
                      :href="`${site.ssl_enabled ? 'https' : 'http'}://${site.primary_domain}${site.mount_path === '/' ? '' : site.mount_path}`"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="font-semibold text-slate-900 hover:text-emerald-600"
                    >{{ site.primary_domain }}</a>
                    <div class="flex flex-wrap items-center gap-1 mt-0.5">
                      <span class="text-[10px] font-mono text-slate-400">{{ site.app_slug }}</span>
                      <span
                        v-if="site.is_catchall_fallback"
                        class="px-1.5 py-0.5 rounded border border-amber-200 bg-amber-50 text-amber-700 text-[10px]"
                      >catch-all</span>
                      <span
                        v-for="alias in site.domain_aliases"
                        :key="alias.domain"
                        class="px-1.5 py-0.5 rounded border text-[10px]"
                        :class="alias.type === 'alias'
                          ? 'border-slate-200 bg-slate-50 text-slate-600'
                          : 'border-blue-200 bg-blue-50 text-blue-700'"
                        :title="alias.type"
                      >{{ alias.domain }}<span v-if="alias.type !== 'alias'"> ({{ alias.type === 'redirect_301' ? '301' : '302' }})</span></span>
                    </div>
                  </div>
                </div>
              </td>
              <td>
                <span class="px-2 py-0.5 rounded border border-slate-200 bg-slate-50 text-slate-700 text-[11px] font-medium">
                  {{ site.runtime_type === 'php' ? `PHP ${site.runtime_version}` : `Python ${site.runtime_version}` }}
                </span>
                <div v-if="site.runtime_type === 'python'" class="text-[10px] text-slate-400 mt-0.5 font-mono">{{ site.entry_point }}</div>
              </td>
              <td class="font-mono text-[11px] text-slate-600">{{ site.mount_path }}</td>
              <td>
                <button
                  @click="openSslModal(site)"
                  :class="sslBadgeClass(site)"
                  class="px-2 py-0.5 rounded border text-[11px] font-medium"
                >
                  {{ sslLabel(site) }}
                </button>
              </td>
              <td class="text-[11px] text-slate-600">
                <span v-if="site.database" class="font-mono">{{ site.database.db_name }}</span>
                <span v-else class="text-slate-400">none</span>
                <div v-if="site.database" class="text-[10px] text-slate-400 font-mono">{{ site.database.instance_key }}</div>
              </td>
              <td>
                <span
                  class="px-2 py-0.5 rounded border text-[11px] font-medium"
                  :class="healthClass(site.health)"
                >{{ site.health?.status || 'unknown' }}</span>
              </td>
              <td class="text-right whitespace-nowrap space-x-2">
                <button @click="openDomainsModal(site)" class="text-emerald-600 hover:underline font-medium">Domains</button>
                <span class="text-slate-300">|</span>
                <button v-if="site.runtime_type === 'php'" @click="openPhpModal(site)" class="text-blue-600 hover:underline">PHP</button>
                <button v-else @click="restartPython(site)" class="text-blue-600 hover:underline">Restart</button>
                <span class="text-slate-300">|</span>
                <button @click="openDatabaseModal(site)" class="text-blue-600 hover:underline">DB</button>
                <span class="text-slate-300">|</span>
                <button @click="openHealthModal(site)" class="text-slate-600 hover:underline">Health</button>
                <span class="text-slate-300">|</span>
                <button
                  v-if="auth.can('files:read')"
                  @click="showFileDirectory(site)"
                  class="text-emerald-600 hover:underline font-medium"
                  title="Show the file directory of the application"
                >Files</button>
                <span v-if="auth.can('files:read')" class="text-slate-300">|</span>
                <button v-if="auth.can('websites:delete')" @click="deleteSite(site)" class="text-rose-600 hover:underline">Del</button>
              </td>
            </tr>
            <tr v-if="!filteredSites.length">
              <td colspan="7" class="text-center text-slate-400 py-8">
                No websites in this category yet. Click "Create site" to create one.
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="px-3 py-2 bg-slate-50 border-t border-slate-200 flex items-center justify-between text-xs">
        <span class="text-slate-500">Total: {{ filteredSites.length }}</span>
        <span class="text-slate-400">Every site runs under its own account ({{ sites[0]?.app_user || 'panel-<slug>' }}-style) with its own runtime.</span>
      </div>
    </div>

    <!-- Create site modal -->
    <div v-if="showSiteModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg shadow-xl w-full max-w-3xl max-h-[90vh] overflow-y-auto p-5 space-y-3">
        <div class="flex items-center justify-between">
          <h3 class="text-sm font-bold text-slate-800">Create website</h3>
          <button class="text-slate-400 hover:text-slate-700" title="Close" @click="closeSiteModal">✕</button>
        </div>

        <!-- The modes of the wizard -->
        <div class="flex items-center gap-1 border-b border-slate-200 pb-2">
          <button
            v-for="mode in createModes"
            :key="mode.id"
            type="button"
            class="px-3 py-1.5 text-xs font-medium rounded transition-colors"
            :class="createMode === mode.id
              ? 'bg-emerald-600 text-white'
              : 'bg-slate-100 text-slate-600 hover:bg-slate-200'"
            @click="selectCreateMode(mode.id)"
          >
            <span class="mr-1">{{ mode.icon }}</span>{{ mode.label }}
          </button>
        </div>

        <p class="text-[11px] text-slate-500">
          {{ createModeHint }}
        </p>

        <!-- Step 1: the form -->
        <div v-if="createStep === 'form'" class="space-y-3">
          <!-- The domains -->
          <div class="space-y-1">
            <label class="block text-[11px] font-medium text-slate-600">
              {{ createMode === 'batch' ? 'Domains (one website per line)' : 'Domain(s)' }}
            </label>
            <textarea
              v-model="newSite.domains"
              rows="3"
              placeholder="example.com&#10;*.example.com&#10;www.example.com:88"
              class="np-input font-mono"
            ></textarea>
            <p class="text-[10px] text-slate-500">
              One domain per line. The first line is the primary domain, every further line becomes an
              additional domain of the website. A wildcard (<span class="font-mono">*.example.com</span>) and
              a port (<span class="font-mono">www.example.com:88</span>) are accepted; without a port the
              website is served on 80 and 443.
            </p>
          </div>

          <!-- The one-click templates -->
          <div v-if="createMode === 'one_click'" class="np-card p-3 space-y-2">
            <div class="grid grid-cols-2 gap-3">
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">Application</label>
                <select v-model="newSite.template" class="np-input" @change="onTemplateChange">
                  <option value="">Please choose…</option>
                  <option v-for="template in templates" :key="template.slug" :value="template.slug">
                    {{ template.name }} ({{ template.category }})
                  </option>
                </select>
              </div>
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">Version</label>
                <select v-model="newSite.template_version" class="np-input" :disabled="!currentTemplate">
                  <option v-for="version in currentTemplate?.versions || []" :key="version.version" :value="version.version">
                    {{ version.version }}
                  </option>
                </select>
              </div>
            </div>
            <p v-if="currentTemplate" class="text-[10px] text-slate-500">
              {{ currentTemplate.description }}
              The release is downloaded from the upstream project and its checksum is verified
              before it is installed.
            </p>
            <p v-else class="text-[10px] text-slate-400">No application is selected yet.</p>
          </div>

          <!-- The Git source -->
          <div v-if="createMode === 'git'" class="np-card p-3 space-y-2">
            <div class="flex items-end gap-2">
              <div class="flex-1 space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">GitHub account or organisation</label>
                <input v-model="gitAccount" placeholder="octocat" class="np-input" />
              </div>
              <button type="button" class="np-btn-secondary" :disabled="busy" @click="connectGitHub">
                <span aria-hidden="true">🔗</span> Connect GitHub
              </button>
            </div>
            <div v-if="gitRepositories.length" class="space-y-1">
              <label class="block text-[11px] font-medium text-slate-600">Public repositories</label>
              <select v-model="gitRepository" class="np-input">
                <option value="">Please choose…</option>
                <option v-for="repo in gitRepositories" :key="repo.full_name" :value="repo.clone_url">
                  {{ repo.full_name }} — {{ repo.description || repo.default_branch }}
                </option>
              </select>
            </div>
            <div class="grid grid-cols-2 gap-3">
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">Repository URL</label>
                <input v-model="gitRepository" placeholder="https://github.com/user/project.git" class="np-input font-mono" />
              </div>
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">Branch or tag</label>
                <input v-model="gitRef" placeholder="main" class="np-input font-mono" />
              </div>
            </div>
            <p class="text-[10px] text-amber-700">
              Only public repositories are supported. A private repository is not read by the panel.
            </p>
          </div>

          <!-- The backups -->
          <div v-if="createMode === 'backup'" class="np-card p-3 space-y-2">
            <div class="flex items-center justify-between">
              <label class="block text-[11px] font-medium text-slate-600">Backup file</label>
              <div class="flex items-center gap-2">
                <input ref="backupFileInput" type="file" class="hidden" accept=".tar.gz,.tgz,.tar,.zip" @change="uploadBackup" />
                <button type="button" class="np-btn-secondary" :disabled="busy" @click="backupFileInput?.click()">
                  <span aria-hidden="true">⬆</span> Upload backup
                </button>
              </div>
            </div>
            <div class="max-h-40 overflow-y-auto border border-slate-200 rounded">
              <label
                v-for="file in backupFiles"
                :key="file.manifest_id || file.path"
                class="flex items-center gap-2 px-2 py-1.5 border-b border-slate-100 last:border-b-0 cursor-pointer hover:bg-slate-50"
              >
                <input type="radio" :value="file" v-model="selectedBackup" name="backup-file" />
                <span class="flex-1 font-mono text-[11px] text-slate-700">{{ file.name }}</span>
                <span class="text-[10px] text-slate-400">{{ formatBytes(file.size_bytes) }}</span>
              </label>
              <p v-if="!backupFiles.length" class="px-2 py-3 text-center text-[11px] text-slate-400">
                No backup archive was found on the host.
              </p>
            </div>
          </div>

          <!-- The shared fields -->
          <div class="np-card p-3 space-y-2">
            <div class="grid grid-cols-2 gap-3">
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">Description</label>
                <input v-model="newSite.description" placeholder="A short description of the website" class="np-input" />
              </div>
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">Website path</label>
                <input v-model="newSite.website_path" :placeholder="suggestedPath" class="np-input font-mono" />
              </div>
            </div>

            <div class="grid grid-cols-2 gap-3">
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">FTP</label>
                <select class="np-input" disabled>
                  <option>Not create (the panel manages the files)</option>
                </select>
              </div>
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">Site category</label>
                <select v-model="newSite.category" class="np-input">
                  <option v-for="category in categories" :key="category" :value="category">{{ category }}</option>
                </select>
              </div>
            </div>

            <div class="np-card p-2 space-y-2 bg-slate-50">
              <label class="flex items-center gap-2">
                <input type="checkbox" v-model="newSite.database_create" />
                <span class="text-[11px] font-medium text-slate-700">Create a database</span>
              </label>
              <div class="grid grid-cols-2 gap-3">
                <div class="space-y-1">
                  <label class="block text-[10px] text-slate-500">Database server</label>
                  <select v-model="newSite.database_instance" class="np-input" :disabled="!newSite.database_create">
                    <option value="">The first server of the host</option>
                    <option v-for="instance in databaseInstances" :key="instance.key" :value="instance.key">
                      {{ instance.engine }} {{ instance.version || instance.key }}
                    </option>
                  </select>
                </div>
                <div class="space-y-1">
                  <label class="block text-[10px] text-slate-500">Character set</label>
                  <select v-model="newSite.database_charset" class="np-input" :disabled="!newSite.database_create">
                    <option value="utf8mb4">utf8mb4</option>
                    <option value="utf8">utf8</option>
                  </select>
                </div>
              </div>
              <div class="grid grid-cols-2 gap-3">
                <div class="space-y-1">
                  <label class="block text-[10px] text-slate-500">Database name</label>
                  <input v-model="newSite.database_name" placeholder="The name of the website" class="np-input font-mono" :disabled="!newSite.database_create" />
                </div>
                <div class="space-y-1">
                  <label class="block text-[10px] text-slate-500">Database user</label>
                  <input v-model="newSite.database_user" placeholder="Generated" class="np-input font-mono" :disabled="!newSite.database_create" />
                </div>
              </div>
              <p class="text-[10px] text-slate-500">
                The panel creates an isolated database with <span class="font-mono">utf8mb4</span> and a
                least-privilege account. The password is generated and written into the environment file
                of the website — it is never shown here.
              </p>
            </div>

            <div class="grid grid-cols-2 gap-3">
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">PHP version</label>
                <select v-model="newSite.php_version" class="np-input">
                  <option v-for="version in phpVersions" :key="version" :value="version">PHP-{{ version.replace('.', '') }}</option>
                </select>
              </div>
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">SSL</label>
                <select v-model="newSite.ssl_mode" class="np-input">
                  <option value="none">None</option>
                  <option value="http01">HTTP-01 (Let's Encrypt)</option>
                  <option value="dns01">DNS-01 (wildcard)</option>
                  <option value="custom">Custom certificate</option>
                </select>
              </div>
            </div>

            <label class="flex items-center gap-2">
              <input type="checkbox" v-model="newSite.create_html_file" />
              <span class="text-[11px] text-slate-700">Create an index.html file when the website has no index file</span>
            </label>
          </div>

          <!-- The other configuration -->
          <div class="border border-slate-200 rounded">
            <button
              type="button"
              class="w-full flex items-center justify-between px-3 py-2 text-[11px] font-semibold text-slate-700 hover:bg-slate-50"
              @click="showOtherConfig = !showOtherConfig"
            >
              <span>Other Config / Edit Config</span>
              <span class="text-slate-400">{{ showOtherConfig ? '▾' : '▸' }}</span>
            </button>
            <div v-if="showOtherConfig" class="px-3 pb-3 space-y-2">
              <div class="grid grid-cols-2 gap-3">
                <div class="space-y-1">
                  <label class="block text-[11px] font-medium text-slate-600">Mount path</label>
                  <input v-model="newSite.mount_path" placeholder="/" class="np-input" />
                </div>
                <div class="space-y-1">
                  <label class="block text-[11px] font-medium text-slate-600">Runtime</label>
                  <select v-model="newSite.runtime_type" class="np-input">
                    <option value="php">PHP (own PHP-FPM pool)</option>
                    <option value="python">Python (WSGI / ASGI)</option>
                  </select>
                  <p v-if="createMode !== 'batch'" class="text-[10px] text-slate-400">
                    A template, a repository and a backup are PHP applications.
                  </p>
                </div>
              </div>
              <div v-if="newSite.runtime_type === 'python'" class="grid grid-cols-2 gap-3">
                <div class="space-y-1">
                  <label class="block text-[11px] font-medium text-slate-600">Server mode</label>
                  <select v-model="newSite.python_server_mode" class="np-input">
                    <option value="gunicorn_wsgi">Gunicorn (WSGI)</option>
                    <option value="gunicorn_asgi">Gunicorn (ASGI)</option>
                    <option value="uvicorn_asgi">Uvicorn (ASGI)</option>
                  </select>
                </div>
                <div class="space-y-1">
                  <label class="block text-[11px] font-medium text-slate-600">Entry point</label>
                  <input v-model="newSite.entry_point" placeholder="app:application" class="np-input" />
                </div>
              </div>
              <label class="flex items-center gap-2">
                <input type="checkbox" v-model="newSite.force_https" />
                <span class="text-[11px] text-slate-700">Redirect HTTP to HTTPS (301)</span>
              </label>
              <label class="flex items-center gap-2">
                <input type="checkbox" v-model="newSite.hsts" />
                <span class="text-[11px] text-slate-700">Send HSTS (Strict-Transport-Security)</span>
              </label>
              <label class="flex items-center gap-2">
                <input type="checkbox" v-model="newSite.is_catchall_fallback" />
                <span class="text-[11px] text-slate-700">Use this site as the default server (catch-all)</span>
              </label>
              <div v-if="newSite.runtime_type === 'php'" class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">PHP overrides</label>
                <div class="grid grid-cols-2 gap-2">
                  <input v-model="newSite.php_settings.memory_limit" placeholder="memory_limit (256M)" class="np-input" />
                  <input v-model="newSite.php_settings.max_execution_time" placeholder="max_execution_time (300)" class="np-input" />
                  <input v-model="newSite.php_settings.upload_max_filesize" placeholder="upload_max_filesize (64M)" class="np-input" />
                  <input v-model="newSite.php_settings.post_max_size" placeholder="post_max_size (64M)" class="np-input" />
                </div>
              </div>
              <div class="space-y-1">
                <div class="flex items-center justify-between">
                  <label class="block text-[11px] font-medium text-slate-600">Environment variables</label>
                  <button type="button" @click="addEnvRow" class="np-btn-secondary">+ Add variable</button>
                </div>
                <div v-for="(row, index) in newSite.envRows" :key="index" class="flex items-center gap-2">
                  <input v-model="row.key" placeholder="SECRET_KEY" class="np-input w-48" />
                  <input v-model="row.value" placeholder="value" class="np-input flex-1" />
                  <button type="button" @click="newSite.envRows.splice(index, 1)" class="text-rose-600 hover:underline">✕</button>
                </div>
              </div>
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-slate-600">Custom nginx directives</label>
                <textarea v-model="newSite.custom_directives" rows="2" class="np-input font-mono"></textarea>
              </div>
            </div>
          </div>

          <div class="flex justify-end gap-2 pt-2 border-t border-slate-200">
            <button @click="closeSiteModal" class="np-btn-secondary">Cancel</button>
            <button @click="goToConfirm" :disabled="busy" class="np-btn-primary">Confirm</button>
          </div>
        </div>

        <!-- Step 2: the confirmation -->
        <div v-else class="space-y-3">
          <div class="np-card p-3">
            <h4 class="text-xs font-bold text-slate-800 mb-2">
              {{ createMode === 'one_click' ? 'Confirm Template Deploy' : 'Confirm the creation' }}
            </h4>
            <table class="np-table">
              <tbody>
                <tr v-for="entry in confirmEntries" :key="entry.label">
                  <td class="w-44 text-slate-500">{{ entry.label }}</td>
                  <td class="font-mono text-slate-700">{{ entry.value }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-if="createMode === 'one_click'" class="text-[11px] text-slate-500">
            The release of {{ currentTemplate?.name }} {{ newSite.template_version }} is downloaded from the
            upstream project, its checksum is verified and its files are published into the root of the
            website. The application is then installed through its own web installer.
          </p>
          <div class="flex justify-between gap-2 pt-2 border-t border-slate-200">
            <button @click="createStep = 'form'" class="np-btn-secondary">Back</button>
            <button @click="createSite" :disabled="busy" class="np-btn-primary">
              {{ busy ? 'Creating…' : (createMode === 'one_click' ? 'Deploy' : 'Create') }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- Domains modal -->
    <div v-if="domainsSite" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg shadow-xl w-full max-w-xl p-5 space-y-3">
        <h3 class="text-sm font-bold text-slate-800">Domains — {{ domainsSite.primary_domain }}</h3>
        <div class="space-y-1">
          <label class="block text-[11px] font-medium text-slate-600">Primary domain</label>
          <input :value="domainsSite.primary_domain" disabled class="np-input bg-slate-50" />
        </div>
        <div class="space-y-1">
          <label class="block text-[11px] font-medium text-slate-600">Additional domains</label>
          <div v-for="alias in domainsSite.domain_aliases" :key="alias.domain" class="flex items-center gap-2">
            <input :value="alias.domain" disabled class="np-input flex-1 bg-slate-50" />
            <select :value="alias.type" @change="changeAliasType(alias, $event)" class="np-input w-40">
              <option value="alias">Alias (same site)</option>
              <option value="redirect_301">Redirect 301</option>
              <option value="redirect_302">Redirect 302</option>
            </select>
            <button @click="removeAlias(alias)" class="text-rose-600 hover:underline">✕</button>
          </div>
        </div>
        <div class="flex items-end gap-2">
          <div class="flex-1 space-y-1">
            <label class="block text-[11px] font-medium text-slate-600">New domain</label>
            <input v-model="newAlias.domain" placeholder="alias.example.com" class="np-input" />
          </div>
          <div class="space-y-1">
            <label class="block text-[11px] font-medium text-slate-600">Type</label>
            <select v-model="newAlias.type" class="np-input w-40">
              <option value="alias">Alias (same site)</option>
              <option value="redirect_301">Redirect 301</option>
              <option value="redirect_302">Redirect 302</option>
            </select>
          </div>
          <button @click="addAlias" :disabled="busy" class="np-btn-primary">Add</button>
        </div>
        <div class="flex justify-end pt-2 border-t border-slate-200">
          <button @click="domainsSite = null" class="np-btn-secondary">Close</button>
        </div>
      </div>
    </div>

    <!-- SSL modal -->
    <div v-if="sslSite" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg shadow-xl w-full max-w-lg p-5 space-y-3">
        <h3 class="text-sm font-bold text-slate-800">SSL — {{ sslSite.primary_domain }}</h3>
        <div class="grid grid-cols-2 gap-3 text-[11px]">
          <div><span class="text-slate-500">Status:</span> <strong>{{ sslSite.ssl_status }}</strong></div>
          <div><span class="text-slate-500">Mode:</span> <strong>{{ sslSite.ssl_mode }}</strong></div>
          <div><span class="text-slate-500">Expires:</span> <strong>{{ sslSite.ssl_expires_at || '—' }}</strong></div>
          <div><span class="text-slate-500">Force HTTPS:</span> <strong>{{ sslSite.force_https ? 'yes' : 'no' }}</strong></div>
        </div>
        <div class="space-y-1">
          <label class="block text-[11px] font-medium text-slate-600">Challenge</label>
          <select v-model="sslMode" class="np-input">
            <option value="http01">HTTP-01 (webroot)</option>
            <option value="dns01">DNS-01 (wildcard, needs a DNS provider)</option>
          </select>
          <p v-if="sslMode !== sslSite.ssl_mode" class="text-[10px] text-amber-700">
            The challenge of the site is changed to {{ sslMode }} when the certificate is issued.
          </p>
        </div>
        <div v-if="sslMode === 'dns01'" class="space-y-1">
          <label class="block text-[11px] font-medium text-slate-600">DNS provider</label>
          <select v-model="sslDnsCredentialId" class="np-input">
            <option :value="null">Select a provider…</option>
            <option v-for="provider in dnsProviders" :key="provider.id" :value="provider.id">
              {{ provider.name }} ({{ provider.provider_type }})
            </option>
          </select>
          <p class="text-[10px] text-slate-500">
            The credentials of the provider are handed to the ACME hook of the host, which publishes the TXT
            record of the challenge and removes it again.
          </p>
        </div>
        <div class="space-y-1">
          <label class="block text-[11px] font-medium text-slate-600">Contact address (optional)</label>
          <input v-model="sslEmail" placeholder="admin@example.com" class="np-input" />
        </div>
        <label class="flex items-center gap-2">
          <input type="checkbox" v-model="sslForceRenew" />
          <span>Force a renewal (ignore the remaining validity)</span>
        </label>
        <label class="flex items-center gap-2">
          <input type="checkbox" v-model="sslForceHttps" />
          <span>Redirect HTTP to HTTPS (301)</span>
        </label>
        <label class="flex items-center gap-2">
          <input type="checkbox" v-model="sslHsts" />
          <span>Send HSTS (Strict-Transport-Security)</span>
        </label>
        <label class="flex items-center gap-2">
          <input type="checkbox" v-model="sslCatchAll" />
          <span>Use this site as the default server (catch-all)</span>
        </label>
        <div class="flex justify-end gap-2 pt-2 border-t border-slate-200">
          <button @click="sslSite = null" class="np-btn-secondary">Close</button>
          <button v-if="sslSite.ssl_enabled" @click="renewCertificate" :disabled="busy" class="np-btn-secondary">Renew</button>
          <button @click="issueCertificate" :disabled="busy" class="np-btn-primary">Issue certificate</button>
        </div>
      </div>
    </div>

    <!-- PHP version modal -->
    <div v-if="phpSite" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg shadow-xl w-full max-w-sm p-5 space-y-3">
        <h3 class="text-sm font-bold text-slate-800">PHP version — {{ phpSite.primary_domain }}</h3>
        <p class="text-[11px] text-slate-500">
          The new pool is validated before the switch, nginx is only reloaded when the new configuration is
          accepted, and the old pool is removed afterwards.
        </p>
        <select v-model="phpVersion" class="np-input">
          <option v-for="version in phpVersions" :key="version" :value="version">PHP {{ version }}</option>
        </select>
        <div class="flex justify-end gap-2 pt-2 border-t border-slate-200">
          <button @click="phpSite = null" class="np-btn-secondary">Cancel</button>
          <button @click="switchPhpVersion" :disabled="busy" class="np-btn-primary">Switch version</button>
        </div>
      </div>
    </div>

    <!-- Database modal -->
    <div v-if="databaseSite" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg shadow-xl w-full max-w-lg p-5 space-y-3">
        <h3 class="text-sm font-bold text-slate-800">Database — {{ databaseSite.primary_domain }}</h3>

        <div v-if="databaseSite.database" class="np-card p-3 space-y-1 text-[11px]">
          <div><span class="text-slate-500">Database:</span> <strong class="font-mono">{{ databaseSite.database.db_name }}</strong></div>
          <div><span class="text-slate-500">User:</span> <strong class="font-mono">{{ databaseSite.database.db_user }}</strong></div>
          <div><span class="text-slate-500">Instance:</span> <strong class="font-mono">{{ databaseSite.database.instance_key }}</strong></div>
          <div>
            <span class="text-slate-500">Target:</span>
            <strong class="font-mono">
              {{ databaseSite.database.host }}:{{ databaseSite.database.port }}
              <span v-if="databaseSite.database.socket_path"> ({{ databaseSite.database.socket_path }})</span>
            </strong>
          </div>
          <p class="text-slate-500">
            The password is written into the environment file of the application
            (<span class="font-mono">/srv/apps/&lt;slug&gt;/.env</span>) and is never shown here.
          </p>
        </div>

        <template v-else>
          <div class="space-y-1">
            <label class="block text-[11px] font-medium text-slate-600">Database instance</label>
            <select v-model="databaseForm.instance_key" class="np-input">
              <option value="">Please choose…</option>
              <option v-for="instance in databaseInstances" :key="instance.key" :value="instance.key">
                {{ instance.engine }} {{ instance.version || instance.key }} ({{ instance.port || instance.socket_path }})
              </option>
            </select>
            <p v-if="!databaseInstances.length" class="text-[10px] text-amber-700">
              No database instance was found on the host - start a MySQL or MariaDB server first.
            </p>
          </div>
          <div class="grid grid-cols-2 gap-3">
            <div class="space-y-1">
              <label class="block text-[11px] font-medium text-slate-600">Database name</label>
              <input v-model="databaseForm.db_name" placeholder="my_site" class="np-input" />
            </div>
            <div class="space-y-1">
              <label class="block text-[11px] font-medium text-slate-600">Database user</label>
              <input v-model="databaseForm.db_user" placeholder="my_site" class="np-input" />
            </div>
          </div>
          <p class="text-[10px] text-slate-500">
            The panel creates an isolated database with a least-privilege account and writes
            <span class="font-mono">DB_HOST</span>, <span class="font-mono">DB_PORT</span>,
            <span class="font-mono">DB_SOCKET</span>, <span class="font-mono">DB_DATABASE</span>,
            <span class="font-mono">DB_USERNAME</span> and <span class="font-mono">DB_PASSWORD</span>
            into the environment file of the application.
          </p>
        </template>

        <div class="flex justify-end gap-2 pt-2 border-t border-slate-200">
          <button @click="databaseSite = null" class="np-btn-secondary">Close</button>
          <button
            v-if="databaseSite.database"
            class="text-rose-600 hover:underline self-center"
            :disabled="busy"
            @click="dropDatabase"
          >Drop database</button>
          <button
            v-else
            class="np-btn-primary"
            :disabled="busy || !databaseForm.instance_key"
            @click="provisionDatabase"
          >Provision & bind</button>
        </div>
      </div>
    </div>

    <!-- Health modal -->
    <div v-if="healthSite" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div class="bg-white rounded-lg shadow-xl w-full max-w-2xl p-5 space-y-3">
        <div class="flex items-center justify-between">
          <h3 class="text-sm font-bold text-slate-800">Health — {{ healthSite.primary_domain }}</h3>
          <button @click="healthSite = null" class="np-btn-secondary">Close</button>
        </div>
        <table class="np-table">
          <thead><tr><th>Check</th><th>Result</th><th>Detail</th></tr></thead>
          <tbody>
            <tr v-for="check in healthChecks" :key="check.name">
              <td class="font-medium">{{ check.name }}</td>
              <td>
                <span :class="check.ok ? 'text-emerald-600' : 'text-rose-600'">{{ check.ok ? 'PASS' : 'FAIL' }}</span>
              </td>
              <td class="text-slate-600">{{ check.detail }}</td>
            </tr>
            <tr v-if="!healthChecks.length">
              <td colspan="3" class="text-center text-slate-400 py-4">The checks have not been run yet.</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { useAuthStore } from '~/stores/auth'

interface AliasRow { domain: string; type: 'alias' | 'redirect_301' | 'redirect_302' }
interface EnvRow { key: string; value: string }
interface HealthCheck { name: string; ok: boolean; detail: string; severity?: string }
interface BackupFile { manifest_id: number | null; name: string; path: string; size_bytes: number; target_identifier: string }
type CreateMode = 'one_click' | 'git' | 'batch' | 'backup'

const auth = useAuthStore()
const { apiFetch } = useApi()

const sites = ref<any[]>([])
const searchQuery = ref('')
const activeProjectTab = ref('all')
const globalError = ref('')
const notice = ref('')
const busy = ref(false)

const phpVersions = ref<string[]>(['8.4', '8.3', '8.2', '8.1', '8.0', '7.4'])
const pythonVersions = ref<string[]>(['3.13', '3.12', '3.11', '3.10'])

const showSiteModal = ref(false)
const domainsSite = ref<any>(null)
const sslSite = ref<any>(null)
const phpSite = ref<any>(null)
const healthSite = ref<any>(null)
const healthChecks = ref<HealthCheck[]>([])

const newAlias = reactive<AliasRow>({ domain: '', type: 'alias' })
const sslMode = ref('http01')
const sslEmail = ref('')
const sslForceRenew = ref(false)
const sslDnsCredentialId = ref<number | null>(null)
const sslForceHttps = ref(false)
const sslHsts = ref(false)
const sslCatchAll = ref(false)
const phpVersion = ref('8.2')
const dnsProviders = ref<any[]>([])
const databaseSite = ref<any>(null)
const databaseInstances = ref<any[]>([])
const databaseForm = reactive({ instance_key: '', db_name: '', db_user: '' })

// The creation wizard -------------------------------------------------------
const createMode = ref<CreateMode>('one_click')
const createStep = ref<'form' | 'confirm'>('form')
const showOtherConfig = ref(false)
const templates = ref<any[]>([])
const gitAccount = ref('')
const gitRepositories = ref<any[]>([])
const gitRepository = ref('')
const gitRef = ref('')
const backupFiles = ref<BackupFile[]>([])
const selectedBackup = ref<BackupFile | null>(null)
const backupFileInput = ref<HTMLInputElement | null>(null)

const createModes: { id: CreateMode; label: string; icon: string; hint: string }[] = [
  {
    id: 'one_click',
    label: 'One-click Deploy',
    icon: '⚡',
    hint: 'Install a released version of an application with one click. The release is downloaded from the upstream project, its checksum is verified and its files are published into the root of the website.',
  },
  {
    id: 'git',
    label: 'Create for Git',
    icon: '⑂',
    hint: 'Create the website from the files of a public Git repository. The repository is cloned on the host and published into the root of the website.',
  },
  {
    id: 'batch',
    label: 'Batch create',
    icon: '☰',
    hint: 'Create several websites at once: every line of the domain list becomes a website of its own with the same configuration.',
  },
  {
    id: 'backup',
    label: 'Create from backup',
    icon: '⭳',
    hint: 'Restore a website from a backup archive of the host, or upload an archive of your own.',
  },
]

const newSite = reactive({
  domains: '',
  description: '',
  website_path: '',
  template: '',
  template_version: '',
  database_create: false,
  database_instance: '',
  database_charset: 'utf8mb4',
  database_name: '',
  database_user: '',
  php_version: '8.4',
  category: 'default',
  create_html_file: true,
  runtime_type: 'php',
  runtime_version: '3.12',
  mount_path: '/',
  entry_point: 'app:application',
  python_server_mode: 'gunicorn_wsgi',
  ssl_mode: 'none',
  force_https: false,
  hsts: false,
  is_catchall_fallback: false,
  custom_directives: '',
  php_settings: {} as Record<string, string>,
  envRows: [] as EnvRow[],
})

const currentTemplate = computed(() => templates.value.find((item) => item.slug === newSite.template) || null)
const createModeHint = computed(() => createModes.find((mode) => mode.id === createMode.value)?.hint || '')

const categories = computed(() => {
  const names = new Set<string>(['default'])
  for (const site of sites.value) {
    if (site.category) names.add(site.category)
  }
  return Array.from(names).sort()
})

const domainLines = computed(() =>
  newSite.domains.split('\n').map((line) => line.trim()).filter(Boolean),
)

const suggestedPath = computed(() => {
  const first = domainLines.value[0] || ''
  return sitePathOf(first)
})

const confirmEntries = computed(() => {
  const entries: { label: string; value: string }[] = []
  const domains = domainLines.value
  entries.push({ label: 'Domain(s)', value: domains.join(', ') || '—' })
  if (createMode.value === 'one_click') {
    entries.push({ label: 'Application', value: currentTemplate.value?.name || '—' })
    entries.push({ label: 'Version', value: newSite.template_version || '—' })
    const digest = currentTemplate.value?.versions?.find(
      (version: any) => version.version === newSite.template_version,
    )?.sha256
    entries.push({ label: 'Checksum', value: digest ? `${digest.slice(0, 16)}…` : '—' })
  }
  if (createMode.value === 'git') {
    entries.push({ label: 'Repository', value: gitRepository.value || '—' })
    entries.push({ label: 'Branch or tag', value: gitRef.value || 'the default branch' })
  }
  if (createMode.value === 'backup') {
    entries.push({ label: 'Backup file', value: selectedBackup.value?.name || '—' })
  }
  entries.push({ label: 'Website path', value: newSite.website_path || suggestedPath.value || '—' })
  entries.push({ label: 'PHP version', value: `PHP-${newSite.php_version.replace('.', '')}` })
  entries.push({ label: 'Category', value: newSite.category })
  entries.push({
    label: 'Database',
    value: newSite.database_create
      ? `${newSite.database_charset} on ${newSite.database_instance || 'the first server of the host'}`
      : 'none',
  })
  entries.push({ label: 'FTP', value: 'not created' })
  entries.push({ label: 'SSL', value: newSite.ssl_mode })
  if (newSite.description) entries.push({ label: 'Description', value: newSite.description })
  return entries
})

const projectTabs = [
  { id: 'all', label: 'All sites' },
  { id: 'php', label: 'PHP projects' },
  { id: 'python', label: 'Python applications' },
  { id: 'catchall', label: 'Catch-all' },
]

const filteredSites = computed(() => {
  return sites.value.filter((site) => {
    if (activeProjectTab.value === 'php' && site.runtime_type !== 'php') return false
    if (activeProjectTab.value === 'python' && site.runtime_type !== 'python') return false
    if (activeProjectTab.value === 'catchall' && !site.is_catchall_fallback) return false
    if (searchQuery.value) {
      const needle = searchQuery.value.toLowerCase()
      const haystack = [site.primary_domain, site.app_slug, ...(site.domain_aliases || []).map((a: AliasRow) => a.domain)]
        .join(' ')
        .toLowerCase()
      if (!haystack.includes(needle)) return false
    }
    return true
  })
})

function errorText(error: unknown): string {
  if (error instanceof Error) return error.message
  if (typeof error === 'string') return error
  return 'The operation failed.'
}

function sslLabel(site: any): string {
  if (!site.ssl_enabled) return site.ssl_mode === 'none' ? 'Not set' : 'Pending'
  if (site.ssl_status === 'active') return 'Active'
  if (site.ssl_status === 'expiring') return 'Expiring'
  if (site.ssl_status === 'failed') return 'Failed'
  return site.ssl_status || 'Pending'
}

function sslBadgeClass(site: any): string {
  if (site.ssl_enabled && site.ssl_status === 'active') return 'border-emerald-200 bg-emerald-50 text-emerald-700'
  if (site.ssl_status === 'failed') return 'border-rose-200 bg-rose-50 text-rose-700'
  return 'border-amber-200 bg-amber-50 text-amber-700'
}

function healthClass(health: any): string {
  if (!health) return 'border-slate-200 bg-slate-50 text-slate-500'
  if (health.status === 'ok') return 'border-emerald-200 bg-emerald-50 text-emerald-700'
  if (health.status === 'degraded') return 'border-amber-200 bg-amber-50 text-amber-700'
  return 'border-slate-200 bg-slate-50 text-slate-500'
}

async function load() {
  try {
    sites.value = await apiFetch<any[]>('/websites')
    const runtimes = await apiFetch<any>('/websites/runtimes')
    if (Array.isArray(runtimes?.php_versions) && runtimes.php_versions.length) {
      phpVersions.value = runtimes.php_versions
    }
    if (Array.isArray(runtimes?.python_versions) && runtimes.python_versions.length) {
      pythonVersions.value = runtimes.python_versions.map((item: any) => item.version)
    }
    if (Array.isArray(runtimes?.database_instances)) {
      databaseInstances.value = runtimes.database_instances
    }
  } catch (error) {
    globalError.value = errorText(error)
  }
  try {
    dnsProviders.value = await apiFetch<any[]>('/dns/providers')
  } catch {
    // The DNS providers are only needed for a wildcard certificate.
    dnsProviders.value = []
  }
  try {
    templates.value = await apiFetch<any[]>('/websites/templates')
  } catch {
    // The catalogue is only needed for a one-click deployment.
    templates.value = []
  }
}

// ---------------------------------------------------------------------------
// The creation wizard
// ---------------------------------------------------------------------------
function sitePathOf(domain: string): string {
  // The root the panel uses for a website - the suggestion of the path field.
  const raw = (domain || '').trim().toLowerCase().replace(/^\*\./, '')
  if (!raw || !/^[a-z0-9.-]+$/.test(raw)) return ''
  let base = raw.replace(/\./g, '-').replace(/[^a-z0-9-]+/g, '-').replace(/-+/g, '-')
  base = base.replace(/^-+/, '').replace(/-+$/, '').slice(0, 63).replace(/-+$/, '')
  if (!base) return ''
  if (!/^[a-z]/.test(base)) base = `app-${base}`
  return `/srv/apps/${base}`
}

function formatBytes(size: number | undefined | null): string {
  const value = Number(size || 0)
  if (!value) return '—'
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KiB`
  if (value < 1024 * 1024 * 1024) return `${(value / (1024 * 1024)).toFixed(1)} MiB`
  return `${(value / (1024 * 1024 * 1024)).toFixed(1)} GiB`
}

function openAddModal() {
  newSite.domains = ''
  newSite.description = ''
  newSite.website_path = ''
  newSite.template = ''
  newSite.template_version = ''
  newSite.database_create = false
  newSite.database_instance = ''
  newSite.database_charset = 'utf8mb4'
  newSite.database_name = ''
  newSite.database_user = ''
  newSite.php_version = phpVersions.value.includes('8.4') ? '8.4' : (phpVersions.value[0] || '8.2')
  newSite.category = 'default'
  newSite.create_html_file = true
  newSite.runtime_type = 'php'
  newSite.runtime_version = pythonVersions.value[0] || '3.12'
  newSite.mount_path = '/'
  newSite.entry_point = 'app:application'
  newSite.python_server_mode = 'gunicorn_wsgi'
  newSite.ssl_mode = 'none'
  newSite.force_https = false
  newSite.hsts = false
  newSite.is_catchall_fallback = false
  newSite.custom_directives = ''
  newSite.php_settings = {}
  newSite.envRows = []
  createMode.value = 'one_click'
  createStep.value = 'form'
  showOtherConfig.value = false
  gitAccount.value = ''
  gitRepositories.value = []
  gitRepository.value = ''
  gitRef.value = ''
  selectedBackup.value = null
  showSiteModal.value = true
}

function closeSiteModal() {
  showSiteModal.value = false
}

async function selectCreateMode(mode: CreateMode) {
  createMode.value = mode
  createStep.value = 'form'
  if (mode === 'backup' && !backupFiles.value.length) {
    await loadBackupFiles()
  }
}

function onTemplateChange() {
  const template = currentTemplate.value
  newSite.template_version = template?.default_version || ''
  if (template?.runtime === 'php') newSite.runtime_type = 'php'
}

async function loadBackupFiles() {
  try {
    backupFiles.value = await apiFetch<BackupFile[]>('/websites/backups/files')
  } catch (error) {
    globalError.value = errorText(error)
    backupFiles.value = []
  }
}

async function connectGitHub() {
  if (!gitAccount.value.trim()) {
    globalError.value = 'The GitHub account or organisation is required.'
    return
  }
  busy.value = true
  globalError.value = ''
  try {
    const result = await apiFetch<any>('/websites/git/connect', {
      method: 'POST',
      body: { provider: 'github', account: gitAccount.value.trim() },
    })
    gitRepositories.value = result?.repositories || []
    if (!gitRepositories.value.length) {
      notice.value = 'The account does not have a public repository.'
    }
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function uploadBackup(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  busy.value = true
  globalError.value = ''
  try {
    const form = new FormData()
    form.append('file', file)
    await apiFetch('/websites/backups/upload', { method: 'POST', body: form })
    await loadBackupFiles()
    const uploaded = backupFiles.value.find((item) => item.name.includes(file.name))
    if (uploaded) selectedBackup.value = uploaded
    notice.value = 'The backup file was uploaded.'
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
    input.value = ''
  }
}

function goToConfirm() {
  const lines = domainLines.value
  if (!lines.length) {
    globalError.value = 'At least one domain is required.'
    return
  }
  if (createMode.value === 'one_click' && !newSite.template) {
    globalError.value = 'Please choose an application.'
    return
  }
  if (createMode.value === 'git' && !gitRepository.value.trim()) {
    globalError.value = 'The repository of the website is required.'
    return
  }
  if (createMode.value === 'backup' && !selectedBackup.value) {
    globalError.value = 'Please choose a backup file.'
    return
  }
  globalError.value = ''
  createStep.value = 'confirm'
}

function addEnvRow() {
  newSite.envRows.push({ key: '', value: '' })
}

async function createSite() {
  busy.value = true
  globalError.value = ''
  try {
    const env_vars: Record<string, string> = {}
    for (const row of newSite.envRows) {
      if (row.key.trim()) env_vars[row.key.trim()] = row.value
    }
    const php_settings: Record<string, string> = {}
    for (const [key, value] of Object.entries(newSite.php_settings || {})) {
      if (value && String(value).trim()) php_settings[key] = String(value).trim()
    }
    const source: Record<string, any> = { mode: 'manual' }
    if (createMode.value === 'one_click') {
      source.mode = 'one_click'
      source.template = newSite.template
      source.template_version = newSite.template_version
    } else if (createMode.value === 'git') {
      source.mode = 'git'
      source.repository_url = gitRepository.value.trim()
      source.git_ref = gitRef.value.trim()
    } else if (createMode.value === 'backup') {
      source.mode = 'backup'
      if (selectedBackup.value?.manifest_id) {
        source.backup_manifest_id = selectedBackup.value.manifest_id
      } else {
        source.backup_path = selectedBackup.value?.path || ''
      }
    }
    const body: Record<string, any> = {
      domains: domainLines.value,
      description: newSite.description.trim(),
      category: newSite.category,
      runtime_type: newSite.runtime_type,
      php_version: newSite.php_version,
      mount_path: newSite.mount_path || '/',
      ssl_mode: newSite.ssl_mode,
      force_https: newSite.force_https,
      hsts: newSite.hsts,
      is_catchall_fallback: newSite.is_catchall_fallback,
      custom_directives: newSite.custom_directives,
      create_html_file: newSite.create_html_file,
      php_settings,
      env_vars,
      source,
      database: {
        create: newSite.database_create,
        instance_key: newSite.database_instance,
        charset: newSite.database_charset,
        db_name: newSite.database_name.trim(),
        db_user: newSite.database_user.trim(),
      },
      ftp: { create: false },
    }
    if (newSite.website_path.trim()) body.website_path = newSite.website_path.trim()
    if (newSite.runtime_type === 'python') {
      body.runtime_version = newSite.runtime_version
      body.entry_point = newSite.entry_point
      body.python_server_mode = newSite.python_server_mode
    }
    if (createMode.value === 'batch') {
      const result = await apiFetch<any>('/websites/batch', { method: 'POST', body })
      const failed = result?.failed || []
      showSiteModal.value = false
      notice.value = failed.length
        ? `${result.created.length} websites were created, ${failed.length} failed: ${failed.map((item: any) => item.domain).join(', ')}`
        : `${result.created.length} websites were created.`
    } else {
      await apiFetch('/websites', { method: 'POST', body })
      showSiteModal.value = false
      notice.value = createMode.value === 'one_click'
        ? 'The application was deployed and the website was created.'
        : 'The website was created and applied to the host.'
    }
    await load()
  } catch (error) {
    globalError.value = errorText(error)
    createStep.value = 'form'
  } finally {
    busy.value = false
  }
}

function openDomainsModal(site: any) {
  domainsSite.value = site
  newAlias.domain = ''
  newAlias.type = 'alias'
}

async function addAlias() {
  if (!domainsSite.value || !newAlias.domain.trim()) return
  busy.value = true
  globalError.value = ''
  try {
    await apiFetch(`/websites/${domainsSite.value.id}/domains`, {
      method: 'POST',
      body: { domain: newAlias.domain.trim(), type: newAlias.type },
    })
    notice.value = `The domain ${newAlias.domain.trim()} was added.`
    newAlias.domain = ''
    await load()
    domainsSite.value = sites.value.find((site) => site.id === domainsSite.value.id) || null
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function removeAlias(alias: AliasRow) {
  if (!domainsSite.value) return
  busy.value = true
  globalError.value = ''
  try {
    await apiFetch(`/websites/${domainsSite.value.id}/domains/${encodeURIComponent(alias.domain)}`, {
      method: 'DELETE',
    })
    notice.value = `The domain ${alias.domain} was removed.`
    await load()
    domainsSite.value = sites.value.find((site) => site.id === domainsSite.value.id) || null
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function changeAliasType(alias: AliasRow, event: Event) {
  if (!domainsSite.value) return
  const type = (event.target as HTMLSelectElement).value as AliasRow['type']
  busy.value = true
  globalError.value = ''
  try {
    await apiFetch(`/websites/${domainsSite.value.id}/domains/${encodeURIComponent(alias.domain)}`, {
      method: 'PATCH',
      body: { type },
    })
    notice.value = `The domain ${alias.domain} now redirects with ${type === 'alias' ? 'no redirect' : type}.`
    await load()
    domainsSite.value = sites.value.find((site) => site.id === domainsSite.value.id) || null
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

function openSslModal(site: any) {
  sslSite.value = site
  sslMode.value = site.ssl_mode === 'dns01' ? 'dns01' : 'http01'
  sslEmail.value = ''
  sslForceRenew.value = false
  sslDnsCredentialId.value = dnsProviders.value.length ? dnsProviders.value[0].id : null
  sslForceHttps.value = !!site.force_https
  sslHsts.value = !!site.hsts
  sslCatchAll.value = !!site.is_catchall_fallback
}

async function issueCertificate() {
  if (!sslSite.value) return
  busy.value = true
  globalError.value = ''
  try {
    // The challenge of the site is part of its configuration, so it is changed
    // before the certificate is issued.
    const settings: Record<string, any> = {}
    if (sslMode.value !== sslSite.value.ssl_mode) settings.ssl_mode = sslMode.value
    if (sslForceHttps.value !== !!sslSite.value.force_https) settings.force_https = sslForceHttps.value
    if (sslHsts.value !== !!sslSite.value.hsts) settings.hsts = sslHsts.value
    if (sslCatchAll.value !== !!sslSite.value.is_catchall_fallback) {
      settings.is_catchall_fallback = sslCatchAll.value
    }
    if (Object.keys(settings).length) {
      await apiFetch(`/websites/${sslSite.value.id}`, { method: 'PUT', body: settings })
    }
    await apiFetch(`/websites/${sslSite.value.id}/ssl/issue`, {
      method: 'POST',
      body: {
        email: sslEmail.value,
        expand: sslForceRenew.value,
        dns_provider_credential_id: sslMode.value === 'dns01' ? sslDnsCredentialId.value : null,
      },
    })
    notice.value = 'The certificate was issued.'
    sslSite.value = null
    await load()
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function renewCertificate() {
  if (!sslSite.value) return
  busy.value = true
  globalError.value = ''
  try {
    await apiFetch(`/websites/${sslSite.value.id}/ssl/renew`, { method: 'POST' })
    notice.value = 'The certificate was renewed.'
    sslSite.value = null
    await load()
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

function openPhpModal(site: any) {
  phpSite.value = site
  phpVersion.value = site.runtime_version || phpVersions.value[0] || '8.2'
}

function openDatabaseModal(site: any) {
  databaseSite.value = site
  databaseForm.instance_key = site.database?.instance_key || ''
  databaseForm.db_name = site.database?.db_name || site.app_slug || ''
  databaseForm.db_user = site.database?.db_user || site.app_slug || ''
}

async function provisionDatabase() {
  if (!databaseSite.value) return
  busy.value = true
  globalError.value = ''
  try {
    await apiFetch(`/websites/${databaseSite.value.id}/database`, {
      method: 'POST',
      body: {
        instance_key: databaseForm.instance_key,
        db_name: databaseForm.db_name.trim(),
        db_user: databaseForm.db_user.trim(),
        create_database: true,
      },
    })
    notice.value = 'The database was provisioned and bound to the website.'
    await load()
    databaseSite.value = sites.value.find((site) => site.id === databaseSite.value.id) || null
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function dropDatabase() {
  if (!databaseSite.value) return
  if (!confirm(`Drop the database ${databaseSite.value.database?.db_name}?`)) return
  busy.value = true
  globalError.value = ''
  try {
    await apiFetch(`/websites/${databaseSite.value.id}/database`, { method: 'DELETE' })
    notice.value = 'The database was removed.'
    await load()
    databaseSite.value = sites.value.find((site) => site.id === databaseSite.value.id) || null
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function switchPhpVersion() {
  if (!phpSite.value) return
  busy.value = true
  globalError.value = ''
  try {
    await apiFetch(`/websites/${phpSite.value.id}/php/switch`, {
      method: 'POST',
      body: { version: phpVersion.value },
    })
    notice.value = `The site now runs on PHP ${phpVersion.value}.`
    phpSite.value = null
    await load()
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function restartPython(site: any) {
  busy.value = true
  globalError.value = ''
  try {
    await apiFetch(`/websites/${site.id}/python/restart`, { method: 'POST' })
    notice.value = 'The application was restarted.'
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function openHealthModal(site: any) {
  healthSite.value = site
  healthChecks.value = []
  busy.value = true
  globalError.value = ''
  try {
    const report = await apiFetch<any>(`/websites/${site.id}/health`)
    healthChecks.value = report?.checks || []
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

function deploymentIdOf(site: any): number | null {
  // A site that is published by a deployment carries the deployment in its
  // application type, for example "deployment-3".
  const appType = String(site?.app_type || '').trim()
  const match = /^deployment-(\d+)$/.exec(appType)
  if (!match) return null
  return Number(match[1])
}

async function showFileDirectory(site: any) {
  // The file manager opens the root of the application, so the files of the
  // website are shown where they are served from.
  const deploymentId = deploymentIdOf(site)
  if (deploymentId) {
    // The site is published by a deployment: its files are the source of the
    // deployment, which lives below the web root.
    globalError.value = ''
    try {
      const id = encodeURIComponent(String(deploymentId))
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
    }
    return
  }
  const root = String(site.document_root || '').trim()
  if (!root) {
    globalError.value = 'This website has no file directory.'
    return
  }
  navigateTo({ path: '/files', query: { path: root } })
}

async function reloadNginx() {
  busy.value = true
  globalError.value = ''
  try {
    await apiFetch('/system/services/control', { method: 'POST', body: { service: 'nginx', action: 'reload' } })
    notice.value = 'nginx was reloaded.'
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function deleteSite(site: any) {
  if (!confirm(`Remove ${site.primary_domain} from the host?`)) return
  busy.value = true
  globalError.value = ''
  try {
    await apiFetch(`/websites/${site.id}`, { method: 'DELETE' })
    notice.value = 'The website was removed.'
    await load()
  } catch (error) {
    globalError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

onMounted(load)
</script>
