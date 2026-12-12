<template>
  <div class="space-y-4">
    <!-- ===================== Header ===================== -->
    <div class="flex items-start justify-between gap-4 flex-wrap">
      <div class="flex items-center gap-2.5">
        <h1 class="text-base font-bold text-slate-900">Docker</h1>
        <span class="px-1.5 py-0.5 rounded bg-slate-800 text-white text-[9px] font-bold">PRO</span>
        <span class="px-1.5 py-0.5 rounded bg-amber-100 text-amber-700 text-[9px] font-bold">FREE</span>
        <span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 text-[9px] font-mono">8.0.8</span>
        <button class="text-[10px] font-semibold text-emerald-600 hover:text-emerald-800 underline underline-offset-2">
          Upgrade now
        </button>
      </div>
      <div class="flex items-center gap-2">
        <span
          v-if="dockerStatus.installed"
          class="inline-flex items-center gap-1.5 px-2 py-1 rounded text-[10px] font-semibold"
          :class="dockerStatus.active ? 'bg-emerald-50 text-emerald-700 border border-emerald-200' : 'bg-rose-50 text-rose-700 border border-rose-200'"
        >
          <span class="w-1.5 h-1.5 rounded-full" :class="dockerStatus.active ? 'bg-emerald-500' : 'bg-rose-500'"></span>
          {{ dockerStatus.active ? `Engine ${serverVersion || 'active'}` : 'Engine stopped' }}
        </span>
        <button class="np-btn-secondary" @click="refreshAll" :disabled="loading">
          <RefreshCw :class="{ 'animate-spin': loading }" class="w-3.5 h-3.5" /> Refresh
        </button>
        <button
          v-if="!dockerStatus.installed"
          class="np-btn-primary"
          @click="installDocker"
          :disabled="busy === 'install'"
        >
          <RotateCw :class="{ 'animate-spin': busy === 'install' }" class="w-3.5 h-3.5" /> Install Docker
        </button>
        <button
          v-else-if="!dockerStatus.active"
          class="np-btn-primary"
          @click="controlService('start')"
          :disabled="busy === 'service'"
        >
          <Play class="w-3.5 h-3.5" /> Start Engine
        </button>
      </div>
    </div>

    <!-- ===================== Top tabs ===================== -->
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
        <span
          v-if="tab.count !== undefined && tab.count !== null"
          class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 text-[10px]"
        >{{ tab.count }}</span>
      </button>
    </div>

    <div v-if="notice" class="px-3 py-2 rounded bg-emerald-50 border border-emerald-200 text-emerald-700 text-xs flex items-start gap-2">
      <CheckCircle2 class="w-4 h-4 shrink-0 mt-px" />
      <span class="flex-1">{{ notice }}</span>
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
        <div class="px-4 py-3 border-b border-slate-200 bg-slate-50/60 flex items-center justify-between">
          <h2 class="text-xs font-bold text-slate-800">Resource Overview</h2>
          <span class="text-[10px] text-slate-500">{{ dockerStatus.active ? 'Live state of the host' : 'The Docker daemon is not running' }}</span>
        </div>
        <div class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-px bg-slate-200">
          <div
            v-for="card in overviewCards"
            :key="card.label"
            class="bg-white p-3.5 flex items-start gap-3"
          >
            <div class="w-8 h-8 rounded-lg flex items-center justify-center shrink-0 border" :class="card.tone">
              <component :is="card.icon" class="w-4 h-4" />
            </div>
            <div class="min-w-0">
              <div class="text-[10px] font-medium text-slate-500 uppercase tracking-wide">{{ card.label }}</div>
              <div class="text-base font-bold text-slate-900 truncate">{{ card.value }}</div>
              <div class="text-[10px] text-slate-400 truncate">{{ card.hint }}</div>
            </div>
          </div>
        </div>
      </div>

      <div class="grid grid-cols-1 xl:grid-cols-3 gap-4">
        <div class="np-card overflow-hidden xl:col-span-2">
          <div class="px-4 py-3 border-b border-slate-200 bg-slate-50/60 flex items-center justify-between">
            <h2 class="text-xs font-bold text-slate-800">Engine</h2>
            <button class="text-[11px] text-emerald-600 hover:text-emerald-800" @click="activeTab = 'settings'">Settings</button>
          </div>
          <div class="p-4 grid grid-cols-2 md:grid-cols-4 gap-3">
            <div v-for="item in engineFacts" :key="item.label" class="rounded border border-slate-200 bg-slate-50/50 p-2.5">
              <div class="text-[10px] text-slate-500">{{ item.label }}</div>
              <div class="text-xs font-bold text-slate-800 truncate font-mono">{{ item.value }}</div>
            </div>
          </div>
        </div>

        <div class="np-card overflow-hidden">
          <div class="px-4 py-3 border-b border-slate-200 bg-slate-50/60 flex items-center justify-between">
            <h2 class="text-xs font-bold text-slate-800">Daemon log</h2>
            <button class="text-[11px] text-emerald-600 hover:text-emerald-800" @click="loadDaemonLogs">Refresh</button>
          </div>
          <pre class="p-3 text-[10px] font-mono text-slate-600 bg-slate-950 text-slate-300 h-56 overflow-auto whitespace-pre-wrap">{{ daemonLogs || 'The log of the daemon is empty.' }}</pre>
        </div>
      </div>
    </div>

    <!-- ===================== CONTAINER ===================== -->
    <div v-else-if="activeTab === 'container'" class="space-y-3">
      <div class="np-card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 bg-slate-50/60">
          <div class="flex items-center gap-2">
            <h2 class="text-xs font-bold text-slate-800">Container List</h2>
            <span class="text-[10px] text-slate-500">{{ containers.length }} container{{ containers.length === 1 ? '' : 's' }}</span>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <select v-model="containerFilter" class="np-input w-32 !py-1">
              <option value="all">All</option>
              <option value="running">Running</option>
              <option value="stopped">Stopped</option>
              <option value="paused">Paused</option>
            </select>
            <div class="relative">
              <Search class="w-3.5 h-3.5 absolute left-2 top-1/2 -translate-y-1/2 text-slate-400" />
              <input v-model="containerSearch" placeholder="Name, image or ID" class="np-input w-52 !py-1 pl-7" />
            </div>
            <button
              class="np-btn-secondary text-rose-700 hover:bg-rose-50"
              :disabled="!selectedContainers.length || busy === 'batch_delete'"
              @click="batchDeleteContainers"
            >
              <Trash2 class="w-3.5 h-3.5" /> Batch delete ({{ selectedContainers.length }})
            </button>
            <button class="np-btn-primary" @click="openCreateContainer()">
              <Plus class="w-3.5 h-3.5" /> Create Container
            </button>
          </div>
        </div>

        <div class="overflow-x-auto">
          <table class="np-table min-w-[1100px]">
            <thead>
              <tr>
                <th class="w-8"><input type="checkbox" :checked="allSelected" @change="toggleAllContainers" /></th>
                <th>Name</th>
                <th>ID</th>
                <th>Status</th>
                <th>Image</th>
                <th>IP</th>
                <th>IPv6</th>
                <th>Port (Host → Container)</th>
                <th>Create time</th>
                <th>Note</th>
                <th class="text-right">Operate</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="c in filteredContainers" :key="c.id" class="hover:bg-slate-50/80">
                <td><input v-model="selectedContainers" type="checkbox" :value="c.id" /></td>
                <td class="font-semibold text-slate-900">{{ c.name || 'unnamed' }}</td>
                <td class="font-mono text-[10px] text-slate-500">
                  <button class="hover:text-emerald-700 inline-flex items-center gap-1" @click="copyText(c.id)">
                    {{ (c.id || '').slice(0, 12) }} <Copy class="w-2.5 h-2.5" />
                  </button>
                </td>
                <td>
                  <span
                    class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-semibold"
                    :class="stateTone(c.state)"
                  >
                    <span class="w-1.5 h-1.5 rounded-full" :class="stateDot(c.state)"></span>
                    {{ c.state || 'unknown' }}
                  </span>
                </td>
                <td class="font-mono text-[10px] text-blue-700">{{ c.image }}</td>
                <td class="font-mono text-[10px] text-slate-600">{{ c.ip || '-' }}</td>
                <td class="font-mono text-[10px] text-slate-600">{{ c.ipv6 || '-' }}</td>
                <td>
                  <div v-if="c.ports && c.ports.length" class="flex flex-wrap gap-1">
                    <span
                      v-for="(p, idx) in c.ports"
                      :key="idx"
                      class="px-1.5 py-0.5 rounded bg-slate-100 border border-slate-200 font-mono text-[10px] text-slate-700"
                    >{{ p.host_port || '-' }} → {{ p.container_port }}/{{ p.protocol }}</span>
                  </div>
                  <span v-else class="text-slate-300 text-[10px]">-</span>
                </td>
                <td class="text-[10px] text-slate-500">{{ c.created || c.running_for || '-' }}</td>
                <td class="text-[10px] text-slate-600 max-w-[160px]">
                  <button class="text-left hover:text-emerald-700" @click="openNoteEditor(c)">
                    {{ c.note || 'Add note' }}
                  </button>
                </td>
                <td class="text-right">
                  <div class="flex items-center justify-end gap-1">
                    <button
                      v-if="c.state !== 'running'"
                      class="p-1 rounded text-emerald-600 hover:bg-emerald-50"
                      title="Start" @click="controlContainer(c.id, 'start')"
                    ><Play class="w-3.5 h-3.5" /></button>
                    <button
                      v-else
                      class="p-1 rounded text-amber-600 hover:bg-amber-50"
                      title="Stop" @click="controlContainer(c.id, 'stop')"
                    ><Square class="w-3.5 h-3.5" /></button>
                    <button class="p-1 rounded text-slate-600 hover:bg-slate-100" title="Restart" @click="controlContainer(c.id, 'restart')">
                      <RotateCw class="w-3.5 h-3.5" />
                    </button>
                    <button class="p-1 rounded text-slate-600 hover:bg-blue-50 hover:text-blue-600" title="Log manage" @click="openLogs(c)">
                      <Terminal class="w-3.5 h-3.5" />
                    </button>
                    <button class="p-1 rounded text-slate-600 hover:bg-amber-50 hover:text-amber-600" title="Clear container log" @click="clearContainerLog(c)">
                      <Eraser class="w-3.5 h-3.5" />
                    </button>
                    <button class="p-1 rounded text-slate-600 hover:bg-slate-100" title="Inspect" @click="openInspect(c)">
                      <Eye class="w-3.5 h-3.5" />
                    </button>
                    <button class="p-1 rounded text-rose-500 hover:bg-rose-50" title="Delete" @click="removeContainer(c)">
                      <Trash2 class="w-3.5 h-3.5" />
                    </button>
                  </div>
                </td>
              </tr>
              <tr v-if="!filteredContainers.length">
                <td colspan="11" class="text-center text-slate-400 py-8">
                  No container found.
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ===================== ONE-CLICK INSTALL ===================== -->
    <div v-else-if="activeTab === 'oneclick'" class="space-y-3">
      <div class="np-card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 bg-slate-50/60">
          <div class="flex items-center gap-2">
            <h2 class="text-xs font-bold text-slate-800">One-Click Install</h2>
            <span class="text-[10px] text-slate-500">{{ oneClickApps.length }} application{{ oneClickApps.length === 1 ? '' : 's' }}</span>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <div class="relative">
              <Search class="w-3.5 h-3.5 absolute left-2 top-1/2 -translate-y-1/2 text-slate-400" />
              <input v-model="oneClickSearch" placeholder="Search app or field" class="np-input w-56 !py-1 pl-7" />
            </div>
            <button class="np-btn-secondary" @click="updateAppList" :disabled="busy === 'app_list'">
              <RefreshCw :class="{ 'animate-spin': busy === 'app_list' }" class="w-3.5 h-3.5" /> Update app list
            </button>
          </div>
        </div>

        <div class="px-4 py-2.5 border-b border-slate-200 flex flex-wrap gap-1.5">
          <button
            v-for="category in oneClickCategories"
            :key="category"
            @click="oneClickCategory = category"
            :class="oneClickCategory === category
              ? 'bg-emerald-600 text-white font-semibold'
              : 'bg-slate-100 text-slate-700 hover:bg-slate-200'"
            class="px-2.5 py-1 rounded-full text-[11px] transition-colors"
          >{{ category }}</button>
        </div>

        <div class="p-4 grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
          <div
            v-for="app in filteredOneClickApps"
            :key="app.slug"
            class="rounded-lg border border-slate-200 hover:border-emerald-400 bg-white p-4 shadow-sm transition-all flex flex-col"
          >
            <div class="flex items-start justify-between gap-2 mb-2">
              <div class="flex items-center gap-2 min-w-0">
                <div class="w-8 h-8 rounded-lg bg-emerald-50 text-emerald-700 border border-emerald-200 flex items-center justify-center shrink-0">
                  <Package class="w-4 h-4" />
                </div>
                <div class="min-w-0">
                  <h3 class="font-bold text-xs text-slate-900 leading-tight truncate">{{ app.name }}</h3>
                  <span class="text-[10px] text-slate-500">{{ app.category }}</span>
                </div>
              </div>
              <span
                v-if="app.installed"
                class="px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-700 text-[9px] font-semibold shrink-0"
              >Installed</span>
            </div>
            <p class="text-[11px] text-slate-600 mb-3 leading-relaxed line-clamp-4">{{ app.description }}</p>
            <div class="font-mono text-[10px] text-slate-500 bg-slate-50 border border-slate-100 rounded p-1.5 mb-3 truncate">
              {{ app.image }}
            </div>
            <button
              class="mt-auto w-full flex items-center justify-center gap-1.5 py-1.5 rounded-md bg-emerald-600 hover:bg-emerald-700 text-white font-semibold text-xs transition-colors"
              @click="openInstallApp(app)"
            >
              <Download class="w-3.5 h-3.5" /> Install
            </button>
          </div>
          <div v-if="!filteredOneClickApps.length" class="col-span-full text-center text-slate-400 py-8">
            No application matches the search.
          </div>
        </div>
      </div>
    </div>

    <!-- ===================== CLOUD IMAGE ===================== -->
    <div v-else-if="activeTab === 'cloud'" class="space-y-3">
      <div class="np-card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 bg-slate-50/60">
          <div class="flex items-center gap-2">
            <h2 class="text-xs font-bold text-slate-800">Cloud image</h2>
            <span class="text-[10px] text-slate-500">{{ cloudImages.length }} image{{ cloudImages.length === 1 ? '' : 's' }}</span>
          </div>
          <div class="relative">
            <Search class="w-3.5 h-3.5 absolute left-2 top-1/2 -translate-y-1/2 text-slate-400" />
            <input v-model="cloudSearch" placeholder="Search image" class="np-input w-56 !py-1 pl-7" />
          </div>
        </div>
        <div class="overflow-x-auto">
          <table class="np-table min-w-[860px]">
            <thead>
              <tr>
                <th>Image</th>
                <th>Stars</th>
                <th>Source</th>
                <th>Description</th>
                <th class="text-right">Operate</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="image in filteredCloudImages" :key="image.name" class="hover:bg-slate-50/80">
                <td class="font-semibold text-slate-900 font-mono text-[11px]">{{ image.name }}</td>
                <td class="text-amber-600 text-[11px] flex items-center gap-1">
                  <Star class="w-3 h-3 fill-current" /> {{ image.stars.toLocaleString() }}
                </td>
                <td>
                  <span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-700 text-[10px] border border-slate-200">{{ image.source }}</span>
                </td>
                <td class="text-[11px] text-slate-600 max-w-[420px]">{{ image.description }}</td>
                <td class="text-right">
                  <div class="flex items-center justify-end gap-1">
                    <button class="np-btn-secondary !py-1" @click="openCreateContainer(image.name)">Create Container</button>
                    <button class="np-btn-primary !py-1" :disabled="busy === 'pull'" @click="pullImage(image.name)">
                      <Download class="w-3.5 h-3.5" /> Pull
                    </button>
                  </div>
                </td>
              </tr>
              <tr v-if="!filteredCloudImages.length">
                <td colspan="5" class="text-center text-slate-400 py-8">No image matches the search.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ===================== LOCAL IMAGE ===================== -->
    <div v-else-if="activeTab === 'local'" class="space-y-3">
      <div class="np-card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 bg-slate-50/60">
          <div class="flex items-center gap-2">
            <h2 class="text-xs font-bold text-slate-800">Local image</h2>
            <span class="text-[10px] text-slate-500">{{ images.length }} image{{ images.length === 1 ? '' : 's' }}</span>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <div class="relative">
              <Search class="w-3.5 h-3.5 absolute left-2 top-1/2 -translate-y-1/2 text-slate-400" />
              <input v-model="imageSearch" placeholder="Filter images" class="np-input w-48 !py-1 pl-7" />
            </div>
            <button class="np-btn-secondary" @click="openBuildImage">Build</button>
            <button class="np-btn-secondary" @click="openImportImage">Import</button>
            <button
              class="np-btn-secondary text-rose-700 hover:bg-rose-50"
              :disabled="!selectedImages.length || busy === 'batch_images'"
              @click="batchDeleteImages"
            >
              <Trash2 class="w-3.5 h-3.5" /> Batch delete ({{ selectedImages.length }})
            </button>
            <button class="np-btn-primary" @click="openPullImage">
              <Download class="w-3.5 h-3.5" /> Pull image
            </button>
          </div>
        </div>
        <div class="overflow-x-auto">
          <table class="np-table min-w-[900px]">
            <thead>
              <tr>
                <th class="w-8"><input type="checkbox" :checked="allImagesSelected" @change="toggleAllImages" /></th>
                <th>ID</th>
                <th>Name</th>
                <th>Size</th>
                <th>Create time</th>
                <th>Containers using image</th>
                <th class="text-right">Operate</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="img in filteredImages" :key="img.id" class="hover:bg-slate-50/80">
                <td><input v-model="selectedImages" type="checkbox" :value="img.id" /></td>
                <td class="font-mono text-[10px] text-slate-500">{{ img.id }}</td>
                <td class="font-semibold text-slate-900 font-mono text-[11px]">{{ img.name }}</td>
                <td class="text-[11px] text-slate-700">{{ img.size || '-' }}</td>
                <td class="text-[10px] text-slate-500">{{ img.created || '-' }}</td>
                <td class="text-[11px] text-slate-600">{{ img.containers || '0' }}</td>
                <td class="text-right">
                  <div class="flex items-center justify-end gap-1">
                    <button class="np-btn-secondary !py-1" @click="openCreateContainer(img.name)">Create Container</button>
                    <button class="p-1 rounded text-rose-500 hover:bg-rose-50" title="Delete" @click="removeImage(img)">
                      <Trash2 class="w-3.5 h-3.5" />
                    </button>
                  </div>
                </td>
              </tr>
              <tr v-if="!filteredImages.length">
                <td colspan="7" class="text-center text-slate-400 py-8">No local image found.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ===================== DOCKER COMPOSE ===================== -->
    <div v-else-if="activeTab === 'compose'" class="space-y-3">
      <div class="np-card overflow-hidden">
        <div class="px-4 py-3 border-b border-slate-200 bg-slate-50/60 flex items-center justify-between">
          <h2 class="text-xs font-bold text-slate-800">Docker Compose Projects</h2>
          <span class="text-[10px] text-slate-500">{{ composeProjects.length }} project{{ composeProjects.length === 1 ? '' : 's' }}</span>
        </div>
        <div class="overflow-x-auto">
          <table class="np-table min-w-[720px]">
            <thead>
              <tr>
                <th>Project</th>
                <th>Services</th>
                <th>Containers</th>
                <th>Running</th>
                <th>Working directory</th>
                <th class="text-right">Operate</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="project in composeProjects" :key="project.name" class="hover:bg-slate-50/80">
                <td class="font-semibold text-slate-900">{{ project.name }}</td>
                <td>
                  <div class="flex flex-wrap gap-1">
                    <span
                      v-for="service in project.services"
                      :key="service.name"
                      class="px-1.5 py-0.5 rounded bg-slate-100 border border-slate-200 text-[10px] text-slate-700"
                    >{{ service.name }} ({{ service.state }})</span>
                  </div>
                </td>
                <td class="text-[11px]">{{ project.containers }}</td>
                <td class="text-[11px] text-emerald-600 font-semibold">{{ project.running }}</td>
                <td class="font-mono text-[10px] text-slate-500">{{ project.working_dir || '-' }}</td>
                <td class="text-right">
                  <button class="np-btn-secondary !py-1 text-rose-700 hover:bg-rose-50" @click="teardownCompose(project.name)">
                    Tear down
                  </button>
                </td>
              </tr>
              <tr v-if="!composeProjects.length">
                <td colspan="6" class="text-center text-slate-400 py-8">No compose project found.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="np-card p-4 space-y-3">
        <div class="flex items-center justify-between">
          <div>
            <h3 class="text-xs font-bold text-slate-900">Create a compose project</h3>
            <p class="text-[10px] text-slate-500">The file is written to the directory of the project below /var/www/compose.</p>
          </div>
          <div class="flex gap-2">
            <button class="np-btn-secondary !py-1" @click="loadComposeSample('nginx_redis')">Nginx + Redis</button>
            <button class="np-btn-secondary !py-1" @click="loadComposeSample('wordpress')">WordPress + MySQL</button>
          </div>
        </div>
        <input v-model="composeProject" placeholder="Project name" class="np-input" />
        <textarea
          v-model="composeYaml"
          rows="12"
          class="w-full p-3 rounded border border-slate-300 bg-slate-950 text-emerald-400 font-mono text-xs focus:outline-none focus:ring-1 focus:ring-emerald-500"
          placeholder="services:&#10;  web:&#10;    image: nginx:alpine"
        ></textarea>
        <div class="flex items-center justify-between">
          <label class="flex items-center gap-2 text-[11px] text-slate-700 cursor-pointer">
            <input v-model="composeRemoveVolumes" type="checkbox" class="rounded border-slate-300 text-emerald-600" />
            Remove the named volumes on teardown
          </label>
          <button class="np-btn-primary" :disabled="busy === 'compose' || !composeProject || !composeYaml" @click="deployCompose">
            <RotateCw :class="{ 'animate-spin': busy === 'compose' }" class="w-3.5 h-3.5" /> Deploy
          </button>
        </div>
        <pre v-if="composeOutput" class="p-3 rounded bg-slate-950 text-emerald-400 font-mono text-[10px] whitespace-pre-wrap max-h-48 overflow-y-auto">{{ composeOutput }}</pre>
      </div>
    </div>

    <!-- ===================== NETWORK ===================== -->
    <div v-else-if="activeTab === 'network'" class="space-y-3">
      <div class="np-card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 bg-slate-50/60">
          <h2 class="text-xs font-bold text-slate-800">Network</h2>
          <button class="np-btn-primary" @click="showCreateNetworkModal = true">
            <Plus class="w-3.5 h-3.5" /> Create network
          </button>
        </div>
        <div class="overflow-x-auto">
          <table class="np-table min-w-[980px]">
            <thead>
              <tr>
                <th>Name</th>
                <th>Driver</th>
                <th>IPv4</th>
                <th>IPv4 gateway</th>
                <th>IPv6</th>
                <th>IPv6 gateway</th>
                <th>Tag</th>
                <th>Create time</th>
                <th class="text-right">Operate</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="net in networks" :key="net.id || net.name" class="hover:bg-slate-50/80">
                <td class="font-semibold text-slate-900">{{ net.name }}</td>
                <td><span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-700 font-mono text-[10px]">{{ net.driver }}</span></td>
                <td class="font-mono text-[10px] text-slate-600">{{ net.ipv4 || '-' }}</td>
                <td class="font-mono text-[10px] text-slate-600">{{ net.ipv4_gateway || '-' }}</td>
                <td class="font-mono text-[10px] text-slate-600">{{ net.ipv6 || '-' }}</td>
                <td class="font-mono text-[10px] text-slate-600">{{ net.ipv6_gateway || '-' }}</td>
                <td class="text-[10px] text-slate-500">{{ net.tag || '-' }}</td>
                <td class="text-[10px] text-slate-500">{{ net.created || '-' }}</td>
                <td class="text-right">
                  <button
                    v-if="!['bridge', 'host', 'none'].includes(net.name)"
                    class="p-1 rounded text-rose-500 hover:bg-rose-50"
                    title="Delete" @click="removeNetwork(net.name)"
                  ><Trash2 class="w-3.5 h-3.5" /></button>
                  <span v-else class="text-slate-400 text-[10px] italic">System</span>
                </td>
              </tr>
              <tr v-if="!networks.length">
                <td colspan="9" class="text-center text-slate-400 py-8">No network found.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ===================== VOLUME ===================== -->
    <div v-else-if="activeTab === 'volume'" class="space-y-3">
      <div class="np-card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 bg-slate-50/60">
          <div class="flex items-center gap-2">
            <h2 class="text-xs font-bold text-slate-800">Volume</h2>
            <span class="text-[10px] text-slate-500">{{ volumes.length }} volume{{ volumes.length === 1 ? '' : 's' }}</span>
          </div>
          <button class="np-btn-primary" @click="showCreateVolumeModal = true">
            <Plus class="w-3.5 h-3.5" /> Create volume
          </button>
        </div>
        <div class="overflow-x-auto">
          <table class="np-table min-w-[820px]">
            <thead>
              <tr>
                <th>Name</th>
                <th>Driver</th>
                <th>Scope</th>
                <th>Mountpoint</th>
                <th>Create time</th>
                <th class="text-right">Operate</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="vol in volumes" :key="vol.name" class="hover:bg-slate-50/80">
                <td class="font-semibold text-slate-900 font-mono text-[11px]">{{ vol.name }}</td>
                <td><span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-700 font-mono text-[10px]">{{ vol.driver }}</span></td>
                <td class="text-[11px]">{{ vol.scope || '-' }}</td>
                <td class="font-mono text-[10px] text-slate-500">{{ vol.mountpoint || '-' }}</td>
                <td class="text-[10px] text-slate-500">{{ vol.created || '-' }}</td>
                <td class="text-right">
                  <button class="p-1 rounded text-rose-500 hover:bg-rose-50" title="Delete" @click="removeVolume(vol.name)">
                    <Trash2 class="w-3.5 h-3.5" />
                  </button>
                </td>
              </tr>
              <tr v-if="!volumes.length">
                <td colspan="6" class="text-center text-slate-400 py-8">No volume found.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ===================== REPOSITORY ===================== -->
    <div v-else-if="activeTab === 'repository'" class="space-y-3">
      <div class="np-card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 bg-slate-50/60">
          <div class="flex items-center gap-2">
            <h2 class="text-xs font-bold text-slate-800">Repository</h2>
            <span class="text-[10px] text-slate-500">{{ registries.length }} configured</span>
          </div>
          <button class="np-btn-primary" @click="openRegistryEditor()">
            <Plus class="w-3.5 h-3.5" /> Add repository
          </button>
        </div>
        <div class="overflow-x-auto">
          <table class="np-table min-w-[760px]">
            <thead>
              <tr>
                <th>Name</th>
                <th>Address</th>
                <th>User</th>
                <th>Password</th>
                <th>Default</th>
                <th class="text-right">Operate</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="registry in registries" :key="registry.id" class="hover:bg-slate-50/80">
                <td class="font-semibold text-slate-900">{{ registry.name }}</td>
                <td class="font-mono text-[10px] text-slate-600">{{ registry.url }}</td>
                <td class="text-[11px] text-slate-600">{{ registry.username || '-' }}</td>
                <td class="text-[11px]">
                  <span v-if="registry.has_password" class="text-emerald-600">Stored</span>
                  <span v-else class="text-slate-400">-</span>
                </td>
                <td>
                  <span v-if="registry.is_default" class="px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-700 text-[10px] font-semibold">Default</span>
                  <span v-else class="text-slate-400 text-[10px]">-</span>
                </td>
                <td class="text-right">
                  <div class="flex items-center justify-end gap-1">
                    <button class="p-1 rounded text-slate-600 hover:bg-slate-100" title="Edit" @click="openRegistryEditor(registry)">
                      <Pencil class="w-3.5 h-3.5" />
                    </button>
                    <button class="p-1 rounded text-rose-500 hover:bg-rose-50" title="Delete" @click="removeRegistry(registry)">
                      <Trash2 class="w-3.5 h-3.5" />
                    </button>
                  </div>
                </td>
              </tr>
              <tr v-if="!registries.length">
                <td colspan="6" class="text-center text-slate-400 py-8">No repository configured.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ===================== SETTINGS ===================== -->
    <div v-else-if="activeTab === 'settings'" class="space-y-3">
      <div class="np-card p-4 space-y-3">
        <div>
          <h2 class="text-xs font-bold text-slate-900">Docker settings</h2>
          <p class="text-[10px] text-slate-500">The defaults the panel uses for every container it creates.</p>
        </div>
        <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
          <div>
            <label class="block text-[10px] font-semibold text-slate-700 mb-1">Default repository</label>
            <input v-model="settingsForm.docker_default_registry" placeholder="registry-1.docker.io" class="np-input" />
          </div>
          <div>
            <label class="block text-[10px] font-semibold text-slate-700 mb-1">Registry mirror</label>
            <input v-model="settingsForm.docker_registry_mirror" placeholder="https://mirror.example.com" class="np-input" />
          </div>
          <div>
            <label class="block text-[10px] font-semibold text-slate-700 mb-1">Size of a log file</label>
            <input v-model="settingsForm.docker_log_max_size" placeholder="10m" class="np-input" />
          </div>
          <div>
            <label class="block text-[10px] font-semibold text-slate-700 mb-1">Number of log files</label>
            <input v-model="settingsForm.docker_log_max_file" placeholder="3" class="np-input" />
          </div>
          <div>
            <label class="block text-[10px] font-semibold text-slate-700 mb-1">Reboot rule</label>
            <select v-model="settingsForm.docker_default_restart_policy" class="np-input">
              <option value="no">no</option>
              <option value="always">always</option>
              <option value="unless-stopped">unless-stopped</option>
              <option value="on-failure">on-failure</option>
            </select>
          </div>
        </div>
        <div class="flex justify-end">
          <button class="np-btn-primary" :disabled="busy === 'settings'" @click="saveSettings">
            <RotateCw :class="{ 'animate-spin': busy === 'settings' }" class="w-3.5 h-3.5" /> Save
          </button>
        </div>
      </div>

      <div class="np-card p-4 space-y-3">
        <div>
          <h2 class="text-xs font-bold text-slate-900">System cleanup</h2>
          <p class="text-[10px] text-slate-500">Remove the stopped containers, the unused images and the unused networks of the host.</p>
        </div>
        <div class="flex flex-wrap items-center gap-3">
          <label class="flex items-center gap-2 text-[11px] text-slate-700 cursor-pointer">
            <input v-model="pruneAllImages" type="checkbox" class="rounded border-slate-300 text-emerald-600" />
            Every unused image
          </label>
          <label class="flex items-center gap-2 text-[11px] text-slate-700 cursor-pointer">
            <input v-model="pruneVolumes" type="checkbox" class="rounded border-slate-300 text-emerald-600" />
            Every unused volume
          </label>
          <button class="np-btn-danger ml-auto" :disabled="busy === 'prune'" @click="runPrune">
            <Trash2 class="w-3.5 h-3.5" /> Clean up
          </button>
        </div>
        <pre v-if="pruneOutput" class="p-3 rounded bg-slate-950 text-emerald-400 font-mono text-[10px] whitespace-pre-wrap max-h-40 overflow-y-auto">{{ pruneOutput }}</pre>
      </div>
    </div>

    <!-- ===================== MODAL: create container ===================== -->
    <div v-if="showCreateModal" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-3xl max-h-[90vh] overflow-y-auto flex flex-col">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between">
          <div class="font-bold text-slate-900 text-sm flex items-center gap-2">
            <Box class="w-4 h-4 text-emerald-600" />
            <span>Create Container</span>
          </div>
          <button @click="showCreateModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>

        <div class="px-5 pt-3">
          <div class="flex items-center gap-1 border-b border-slate-200">
            <button
              v-for="mode in createModes"
              :key="mode.key"
              @click="createMode = mode.key"
              :class="createMode === mode.key
                ? 'border-emerald-600 text-emerald-700'
                : 'border-transparent text-slate-500 hover:text-slate-800'"
              class="px-3 py-2 text-xs font-medium border-b-2 -mb-px transition-colors"
            >{{ mode.label }}</button>
          </div>
        </div>

        <div class="p-5 space-y-3.5 text-xs">
          <!-- The command of the container -->
          <div v-if="createMode === 'command'">
            <label class="block font-semibold text-slate-700 mb-1">Command</label>
            <textarea
              v-model="createForm.command"
              rows="4"
              class="w-full p-2.5 rounded border border-slate-300 bg-slate-950 text-emerald-400 font-mono text-xs focus:outline-none focus:ring-1 focus:ring-emerald-500"
              placeholder="docker run -d --name web -p 8080:80 nginx:alpine"
            ></textarea>
            <p class="text-[10px] text-slate-500 mt-1">
              The command is read by the panel: the image, the name, the ports and the volumes of the command are used for the container.
            </p>
            <div class="flex flex-wrap gap-1 mt-1.5">
              <button
                v-for="sample in commandSamples"
                :key="sample"
                class="px-1.5 py-0.5 rounded bg-slate-100 hover:bg-slate-200 text-slate-600 font-mono text-[9px]"
                @click="createForm.command = sample"
              >{{ sample }}</button>
            </div>
          </div>

          <!-- The arrangement of the container -->
          <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div>
              <label class="block font-semibold text-slate-700 mb-1">Image <span class="text-rose-500">*</span></label>
              <input v-model="createForm.image" placeholder="nginx:alpine" class="np-input font-mono" />
            </div>
            <div>
              <label class="block font-semibold text-slate-700 mb-1">Name</label>
              <input v-model="createForm.name" placeholder="my-web-app" class="np-input font-mono" />
            </div>
          </div>

          <!-- The ports -->
          <div>
            <div class="flex items-center justify-between mb-1">
              <label class="font-semibold text-slate-700">Port (Host → Container)</label>
              <button class="text-emerald-600 hover:underline text-[10px]" @click="addPort">+ Add</button>
            </div>
            <div class="space-y-1.5">
              <div v-for="(port, idx) in createForm.ports" :key="idx" class="flex items-center gap-2">
                <input v-model="port.host" placeholder="8080" class="np-input flex-1 font-mono" />
                <span class="text-slate-400">→</span>
                <input v-model="port.container" placeholder="80" class="np-input flex-1 font-mono" />
                <select v-model="port.protocol" class="np-input w-20">
                  <option value="tcp">tcp</option>
                  <option value="udp">udp</option>
                </select>
                <button class="text-rose-500 hover:text-rose-700 p-1" @click="createForm.ports.splice(idx, 1)"><X class="w-3.5 h-3.5" /></button>
              </div>
              <div v-if="!createForm.ports.length" class="text-[10px] text-slate-400 italic">No port published.</div>
            </div>
          </div>

          <!-- The environment -->
          <div>
            <div class="flex items-center justify-between mb-1">
              <label class="font-semibold text-slate-700">Environment</label>
              <button class="text-emerald-600 hover:underline text-[10px]" @click="addEnv">+ Add</button>
            </div>
            <div class="space-y-1.5">
              <div v-for="(item, idx) in createForm.envs" :key="idx" class="flex items-center gap-2">
                <input v-model="item.key" placeholder="KEY" class="np-input flex-1 font-mono" />
                <span>=</span>
                <input v-model="item.value" placeholder="VALUE" class="np-input flex-1" />
                <button class="text-rose-500 hover:text-rose-700 p-1" @click="createForm.envs.splice(idx, 1)"><X class="w-3.5 h-3.5" /></button>
              </div>
              <div v-if="!createForm.envs.length" class="text-[10px] text-slate-400 italic">No environment variable.</div>
            </div>
          </div>

          <!-- The volumes -->
          <div>
            <div class="flex items-center justify-between mb-1">
              <label class="font-semibold text-slate-700">Volume (Source → Target)</label>
              <button class="text-emerald-600 hover:underline text-[10px]" @click="addVolume">+ Add</button>
            </div>
            <div class="space-y-1.5">
              <div v-for="(item, idx) in createForm.volumes" :key="idx" class="flex items-center gap-2">
                <input v-model="item.source" placeholder="app_data or /var/www/data" class="np-input flex-1 font-mono" />
                <span class="text-slate-400">→</span>
                <input v-model="item.target" placeholder="/var/lib/app" class="np-input flex-1 font-mono" />
                <button class="text-rose-500 hover:text-rose-700 p-1" @click="createForm.volumes.splice(idx, 1)"><X class="w-3.5 h-3.5" /></button>
              </div>
              <div v-if="!createForm.volumes.length" class="text-[10px] text-slate-400 italic">No volume mounted.</div>
            </div>
          </div>

          <!-- The reboot rule -->
          <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div>
              <label class="block font-semibold text-slate-700 mb-1">Reboot rule</label>
              <select v-model="createForm.restart_policy" class="np-input">
                <option value="unless-stopped">unless-stopped</option>
                <option value="always">always</option>
                <option value="on-failure">on-failure</option>
                <option value="no">no</option>
              </select>
            </div>
            <div>
              <label class="block font-semibold text-slate-700 mb-1">Network</label>
              <select v-model="createForm.network" class="np-input">
                <option value="">Default</option>
                <option v-for="net in networks" :key="net.name" :value="net.name">{{ net.name }}</option>
              </select>
            </div>
          </div>

          <!-- The more configuration -->
          <details class="border border-slate-200 rounded p-2.5">
            <summary class="cursor-pointer text-[11px] font-semibold text-slate-700 select-none">More configuration</summary>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-3 mt-2.5">
              <div>
                <label class="block font-semibold text-slate-700 mb-1">Entrypoint</label>
                <input v-model="createForm.entrypoint" placeholder="/entrypoint.sh" class="np-input font-mono" />
              </div>
              <div>
                <label class="block font-semibold text-slate-700 mb-1">Working directory</label>
                <input v-model="createForm.working_dir" placeholder="/app" class="np-input font-mono" />
              </div>
              <div>
                <label class="block font-semibold text-slate-700 mb-1">User</label>
                <input v-model="createForm.user" placeholder="www-data" class="np-input font-mono" />
              </div>
              <div>
                <label class="block font-semibold text-slate-700 mb-1">Hostname</label>
                <input v-model="createForm.hostname" placeholder="web" class="np-input font-mono" />
              </div>
              <div>
                <label class="block font-semibold text-slate-700 mb-1">Memory limit</label>
                <input v-model="createForm.memory_limit" placeholder="512m" class="np-input font-mono" />
              </div>
              <div>
                <label class="block font-semibold text-slate-700 mb-1">CPUs</label>
                <input v-model="createForm.cpus" placeholder="1.5" class="np-input font-mono" />
              </div>
              <div>
                <label class="block font-semibold text-slate-700 mb-1">Log driver</label>
                <select v-model="createForm.log_driver" class="np-input">
                  <option value="">Default</option>
                  <option value="json-file">json-file</option>
                  <option value="local">local</option>
                  <option value="journald">journald</option>
                  <option value="syslog">syslog</option>
                  <option value="none">none</option>
                </select>
              </div>
              <div>
                <label class="block font-semibold text-slate-700 mb-1">Size of a log file</label>
                <input v-model="createForm.log_max_size" placeholder="10m" class="np-input font-mono" />
              </div>
              <div>
                <label class="block font-semibold text-slate-700 mb-1">Number of log files</label>
                <input v-model="createForm.log_max_file" placeholder="3" class="np-input font-mono" />
              </div>
              <div class="md:col-span-2">
                <label class="block font-semibold text-slate-700 mb-1">Note</label>
                <input v-model="createForm.note" placeholder="What this container does" class="np-input" />
              </div>
              <label class="md:col-span-2 flex items-center gap-2 text-slate-700 cursor-pointer">
                <input v-model="createForm.privileged" type="checkbox" class="rounded border-slate-300 text-emerald-600" />
                Give the container the privileges of the host
              </label>
            </div>
          </details>
        </div>

        <div class="px-5 py-3 border-t border-slate-200 bg-slate-50 flex items-center justify-end gap-2">
          <button class="np-btn-secondary" @click="showCreateModal = false">Cancel</button>
          <button class="np-btn-primary" :disabled="busy === 'create' || !createForm.image" @click="submitCreateContainer">
            <RotateCw :class="{ 'animate-spin': busy === 'create' }" class="w-3.5 h-3.5" /> Create
          </button>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: install application ===================== -->
    <div v-if="showInstallAppModal" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-lg flex flex-col">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between">
          <div class="font-bold text-slate-900 text-sm flex items-center gap-2">
            <Package class="w-4 h-4 text-emerald-600" />
            <span>Install {{ selectedApp?.name }}</span>
          </div>
          <button @click="showInstallAppModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-5 space-y-3 text-xs">
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Name of the container</label>
            <input v-model="installForm.name" class="np-input font-mono" />
          </div>
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Port (one per line, Host → Container)</label>
            <textarea v-model="installForm.ports" rows="3" class="np-input font-mono"></textarea>
          </div>
          <div v-if="Object.keys(installForm.env).length">
            <label class="block font-semibold text-slate-700 mb-1">Environment</label>
            <div v-for="(value, key) in installForm.env" :key="key" class="mb-1.5">
              <label class="block text-[10px] font-mono text-slate-500">{{ key }}</label>
              <input v-model="installForm.env[key]" class="np-input" />
            </div>
          </div>
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Volume (one per line, Source → Target)</label>
            <textarea v-model="installForm.volumes" rows="2" class="np-input font-mono"></textarea>
          </div>
        </div>
        <div class="px-5 py-3 border-t border-slate-200 bg-slate-50 flex items-center justify-end gap-2">
          <button class="np-btn-secondary" @click="showInstallAppModal = false">Cancel</button>
          <button class="np-btn-primary" :disabled="busy === 'install_app'" @click="submitInstallApp">
            <Download class="w-3.5 h-3.5" /> Install
          </button>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: pull image ===================== -->
    <div v-if="showPullModal" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-md flex flex-col">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between">
          <span class="font-bold text-slate-900 text-sm">Pull image</span>
          <button @click="showPullModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-5 space-y-3 text-xs">
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Image</label>
            <input v-model="pullImageRef" placeholder="redis:7-alpine" class="np-input font-mono" />
          </div>
          <div class="flex flex-wrap gap-1">
            <button
              v-for="chip in popularImages"
              :key="chip"
              class="px-2 py-0.5 rounded bg-slate-100 hover:bg-slate-200 font-mono text-[10px] text-slate-700"
              @click="pullImageRef = chip"
            >{{ chip }}</button>
          </div>
        </div>
        <div class="px-5 py-3 border-t border-slate-200 bg-slate-50 flex items-center justify-end gap-2">
          <button class="np-btn-secondary" @click="showPullModal = false">Cancel</button>
          <button class="np-btn-primary" :disabled="busy === 'pull' || !pullImageRef" @click="submitPullImage">
            <RotateCw :class="{ 'animate-spin': busy === 'pull' }" class="w-3.5 h-3.5" /> Pull
          </button>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: build image ===================== -->
    <div v-if="showBuildModal" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-md flex flex-col">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between">
          <span class="font-bold text-slate-900 text-sm">Build image</span>
          <button @click="showBuildModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-5 space-y-3 text-xs">
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Context of the build</label>
            <input v-model="buildForm.context_path" placeholder="/var/www/my-app" class="np-input font-mono" />
          </div>
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Dockerfile</label>
            <input v-model="buildForm.dockerfile" placeholder="Dockerfile" class="np-input font-mono" />
          </div>
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Name of the image</label>
            <input v-model="buildForm.tag" placeholder="my-app:latest" class="np-input font-mono" />
          </div>
        </div>
        <div class="px-5 py-3 border-t border-slate-200 bg-slate-50 flex items-center justify-end gap-2">
          <button class="np-btn-secondary" @click="showBuildModal = false">Cancel</button>
          <button class="np-btn-primary" :disabled="busy === 'build' || !buildForm.tag || !buildForm.context_path" @click="submitBuildImage">
            <RotateCw :class="{ 'animate-spin': busy === 'build' }" class="w-3.5 h-3.5" /> Build
          </button>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: import image ===================== -->
    <div v-if="showImportModal" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-md flex flex-col">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between">
          <span class="font-bold text-slate-900 text-sm">Import image</span>
          <button @click="showImportModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-5 space-y-3 text-xs">
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Archive of the image</label>
            <input v-model="importForm.archive_path" placeholder="/var/www/my-app.tar" class="np-input font-mono" />
          </div>
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="block font-semibold text-slate-700 mb-1">Repository</label>
              <input v-model="importForm.repository" placeholder="my-app" class="np-input font-mono" />
            </div>
            <div>
              <label class="block font-semibold text-slate-700 mb-1">Tag</label>
              <input v-model="importForm.tag" placeholder="latest" class="np-input font-mono" />
            </div>
          </div>
        </div>
        <div class="px-5 py-3 border-t border-slate-200 bg-slate-50 flex items-center justify-end gap-2">
          <button class="np-btn-secondary" @click="showImportModal = false">Cancel</button>
          <button class="np-btn-primary" :disabled="busy === 'import' || !importForm.archive_path" @click="submitImportImage">
            <RotateCw :class="{ 'animate-spin': busy === 'import' }" class="w-3.5 h-3.5" /> Import
          </button>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: repository ===================== -->
    <div v-if="showRegistryModal" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-md flex flex-col">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between">
          <span class="font-bold text-slate-900 text-sm">{{ selectedRegistry ? 'Edit repository' : 'Add repository' }}</span>
          <button @click="showRegistryModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-5 space-y-3 text-xs">
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Name</label>
            <input v-model="registryForm.name" placeholder="Docker Hub" class="np-input" />
          </div>
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Address</label>
            <input v-model="registryForm.url" placeholder="registry-1.docker.io" class="np-input font-mono" />
          </div>
          <div>
            <label class="block font-semibold text-slate-700 mb-1">User</label>
            <input v-model="registryForm.username" class="np-input font-mono" />
          </div>
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Password</label>
            <input v-model="registryForm.password" type="password" class="np-input" />
          </div>
          <label class="flex items-center gap-2 text-slate-700 cursor-pointer">
            <input v-model="registryForm.is_default" type="checkbox" class="rounded border-slate-300 text-emerald-600" />
            The default repository of the host
          </label>
        </div>
        <div class="px-5 py-3 border-t border-slate-200 bg-slate-50 flex items-center justify-end gap-2">
          <button class="np-btn-secondary" @click="showRegistryModal = false">Cancel</button>
          <button class="np-btn-primary" :disabled="busy === 'registry' || !registryForm.name || !registryForm.url" @click="submitRegistry">
            Save
          </button>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: note of a container ===================== -->
    <div v-if="showNoteModal" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-sm flex flex-col">
        <div class="px-4 py-3 border-b border-slate-200 flex items-center justify-between">
          <span class="font-bold text-slate-900 text-xs">Note of the container</span>
          <button @click="showNoteModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-4 space-y-3 text-xs">
          <input v-model="noteText" placeholder="What this container does" class="np-input" />
        </div>
        <div class="px-4 py-2.5 border-t border-slate-200 bg-slate-50 flex items-center justify-end gap-2">
          <button class="np-btn-secondary" @click="showNoteModal = false">Cancel</button>
          <button class="np-btn-primary" :disabled="busy === 'note'" @click="submitNote">Save</button>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: create volume ===================== -->
    <div v-if="showCreateVolumeModal" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-sm flex flex-col">
        <div class="px-4 py-3 border-b border-slate-200 flex items-center justify-between">
          <span class="font-bold text-slate-900 text-xs">Create volume</span>
          <button @click="showCreateVolumeModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-4 space-y-3 text-xs">
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Name</label>
            <input v-model="newVolumeName" placeholder="my_app_data" class="np-input font-mono" />
          </div>
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Driver</label>
            <input v-model="newVolumeDriver" placeholder="local" class="np-input font-mono" />
          </div>
        </div>
        <div class="px-4 py-2.5 border-t border-slate-200 bg-slate-50 flex items-center justify-end gap-2">
          <button class="np-btn-secondary" @click="showCreateVolumeModal = false">Cancel</button>
          <button class="np-btn-primary" :disabled="!newVolumeName || busy === 'volume'" @click="submitCreateVolume">Create</button>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: create network ===================== -->
    <div v-if="showCreateNetworkModal" class="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-xl w-full max-w-sm flex flex-col">
        <div class="px-4 py-3 border-b border-slate-200 flex items-center justify-between">
          <span class="font-bold text-slate-900 text-xs">Create network</span>
          <button @click="showCreateNetworkModal = false" class="text-slate-400 hover:text-slate-600"><X class="w-4 h-4" /></button>
        </div>
        <div class="p-4 space-y-3 text-xs">
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Name</label>
            <input v-model="newNetworkName" placeholder="backend-network" class="np-input font-mono" />
          </div>
          <div>
            <label class="block font-semibold text-slate-700 mb-1">Driver</label>
            <select v-model="newNetworkDriver" class="np-input">
              <option value="bridge">bridge</option>
              <option value="host">host</option>
              <option value="overlay">overlay</option>
            </select>
          </div>
        </div>
        <div class="px-4 py-2.5 border-t border-slate-200 bg-slate-50 flex items-center justify-end gap-2">
          <button class="np-btn-secondary" @click="showCreateNetworkModal = false">Cancel</button>
          <button class="np-btn-primary" :disabled="!newNetworkName || busy === 'network'" @click="submitCreateNetwork">Create</button>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: logs of a container ===================== -->
    <div v-if="showLogsModal" class="fixed inset-0 z-50 bg-slate-900/50 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-slate-950 text-slate-100 rounded-lg border border-slate-800 shadow-2xl w-full max-w-4xl max-h-[85vh] flex flex-col">
        <div class="px-4 py-3 border-b border-slate-800 flex items-center justify-between gap-2">
          <div class="flex items-center gap-2 min-w-0">
            <Terminal class="w-4 h-4 text-emerald-400 shrink-0" />
            <span class="font-bold text-xs truncate">Log of <strong class="text-emerald-400 font-mono">{{ selectedContainer?.name }}</strong></span>
          </div>
          <div class="flex items-center gap-2 text-xs">
            <select v-model="logTailCount" @change="refreshLogs" class="bg-slate-900 border border-slate-700 rounded px-2 py-1 text-[11px] text-slate-200">
              <option :value="50">50 lines</option>
              <option :value="100">100 lines</option>
              <option :value="250">250 lines</option>
              <option :value="500">500 lines</option>
              <option :value="1000">1000 lines</option>
            </select>
            <button class="p-1 rounded bg-slate-900 text-slate-300 hover:text-white" title="Refresh" @click="refreshLogs">
              <RefreshCw :class="{ 'animate-spin': logsLoading }" class="w-3.5 h-3.5" />
            </button>
            <button class="p-1 rounded bg-slate-900 text-slate-300 hover:text-white" title="Copy" @click="copyText(activeLogsContent)">
              <Copy class="w-3.5 h-3.5" />
            </button>
            <button class="p-1 rounded bg-slate-900 text-amber-300 hover:text-amber-100" title="Clear the log" @click="clearContainerLog(selectedContainer)">
              <Eraser class="w-3.5 h-3.5" />
            </button>
            <button class="text-slate-400 hover:text-white" @click="showLogsModal = false"><X class="w-4 h-4" /></button>
          </div>
        </div>
        <div class="p-4 flex-1 overflow-y-auto font-mono text-[11px] leading-relaxed whitespace-pre-wrap select-text">
          <div v-if="activeLogsContent">{{ activeLogsContent }}</div>
          <div v-else-if="logsLoading" class="text-slate-500 italic">Reading the log…</div>
          <div v-else class="text-slate-500 italic">The log of the container is empty.</div>
        </div>
      </div>
    </div>

    <!-- ===================== MODAL: inspection ===================== -->
    <div v-if="showInspectModal" class="fixed inset-0 z-50 bg-slate-900/50 backdrop-blur-xs flex items-center justify-center p-4">
      <div class="bg-white rounded-lg border border-slate-200 shadow-2xl w-full max-w-3xl max-h-[85vh] flex flex-col">
        <div class="px-5 py-3 border-b border-slate-200 flex items-center justify-between">
          <span class="font-bold text-slate-900 text-sm flex items-center gap-2">
            <Eye class="w-4 h-4 text-emerald-600" /> Inspection of {{ selectedContainer?.name }}
          </span>
          <button class="text-slate-400 hover:text-slate-600" @click="showInspectModal = false"><X class="w-4 h-4" /></button>
        </div>
        <pre class="p-4 flex-1 overflow-y-auto font-mono text-[10px] bg-slate-950 text-emerald-400 rounded-b">{{ JSON.stringify(inspectData, null, 2) }}</pre>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import {
  AlertTriangle,
  Box,
  CheckCircle2,
  Copy,
  Download,
  Eraser,
  Eye,
  HardDrive,
  Layers,
  Network,
  Package,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  RotateCw,
  Search,
  Square,
  Star,
  Terminal,
  Trash2,
  X,
} from 'lucide-vue-next'

type TabKey =
  | 'overview'
  | 'container'
  | 'oneclick'
  | 'cloud'
  | 'local'
  | 'compose'
  | 'network'
  | 'volume'
  | 'repository'
  | 'settings'

const { apiFetch } = useApi()

const activeTab = ref<TabKey>('overview')
const loading = ref(false)
const busy = ref('')
const error = ref('')
const notice = ref('')

// The state of the host
const dockerStatus = ref<any>({ installed: false, active: false, version: {}, info: {} })
const overview = ref<any>({
  containers: 0,
  containers_running: 0,
  compose_projects: 0,
  images: 0,
  networks: 0,
  volumes: 0,
  registries: 0,
  space: {},
  space_text: {},
})
const containers = ref<any[]>([])
const images = ref<any[]>([])
const networks = ref<any[]>([])
const volumes = ref<any[]>([])
const composeProjects = ref<any[]>([])
const registries = ref<any[]>([])
const oneClickApps = ref<any[]>([])
const oneClickCategories = ref<string[]>([])
const cloudImages = ref<any[]>([])
const daemonLogs = ref('')

// The filters
const containerFilter = ref('all')
const containerSearch = ref('')
const selectedContainers = ref<string[]>([])
const imageSearch = ref('')
const selectedImages = ref<string[]>([])
const oneClickSearch = ref('')
const oneClickCategory = ref('All')
const cloudSearch = ref('')

// The modals
const showCreateModal = ref(false)
const createMode = ref<'manual' | 'command'>('manual')
const showInstallAppModal = ref(false)
const showPullModal = ref(false)
const showBuildModal = ref(false)
const showImportModal = ref(false)
const showRegistryModal = ref(false)
const showNoteModal = ref(false)
const showCreateVolumeModal = ref(false)
const showCreateNetworkModal = ref(false)
const showLogsModal = ref(false)
const showInspectModal = ref(false)

// The forms
const createForm = ref<any>({
  image: '',
  name: '',
  command: '',
  entrypoint: '',
  ports: [] as any[],
  envs: [] as any[],
  volumes: [] as any[],
  network: '',
  restart_policy: 'unless-stopped',
  working_dir: '',
  user: '',
  hostname: '',
  memory_limit: '',
  cpus: '',
  log_driver: '',
  log_max_size: '',
  log_max_file: '',
  note: '',
  privileged: false,
})
const selectedApp = ref<any>(null)
const installForm = ref<any>({ name: '', ports: '', env: {}, volumes: '' })
const pullImageRef = ref('')
const buildForm = ref({ context_path: '', dockerfile: 'Dockerfile', tag: '' })
const importForm = ref({ archive_path: '', repository: '', tag: 'latest' })
const selectedRegistry = ref<any>(null)
const registryForm = ref<any>({ name: '', url: '', username: '', password: '', is_default: false })
const noteText = ref('')
const noteTarget = ref<any>(null)
const newVolumeName = ref('')
const newVolumeDriver = ref('local')
const newNetworkName = ref('')
const newNetworkDriver = ref('bridge')

// The compose project
const composeProject = ref('')
const composeYaml = ref('')
const composeRemoveVolumes = ref(false)
const composeOutput = ref('')

// The settings
const settingsForm = ref<any>({
  docker_default_registry: '',
  docker_registry_mirror: '',
  docker_log_max_size: '10m',
  docker_log_max_file: '3',
  docker_default_restart_policy: 'unless-stopped',
})
const pruneAllImages = ref(false)
const pruneVolumes = ref(false)
const pruneOutput = ref('')

// The logs
const selectedContainer = ref<any>(null)
const activeLogsContent = ref('')
const logTailCount = ref(100)
const logsLoading = ref(false)
const inspectData = ref<any>(null)

const createModes = [
  { key: 'manual', label: 'Manual create' },
  { key: 'command', label: 'Command create' },
]

const commandSamples = [
  'docker run -d --name web -p 8080:80 nginx:alpine',
  'docker run -d --name db -e POSTGRES_PASSWORD=secret postgres:16-alpine',
]

const popularImages = [
  'redis:7-alpine',
  'nginx:alpine',
  'postgres:16-alpine',
  'mariadb:11',
  'node:20-alpine',
  'python:3.12-slim',
]

const tabs = computed(() => [
  { key: 'overview' as TabKey, label: 'Overview', icon: Box },
  { key: 'container' as TabKey, label: 'Container', icon: Layers, count: containers.value.length },
  { key: 'oneclick' as TabKey, label: 'One-Click Install', icon: Package, count: oneClickApps.value.length },
  { key: 'cloud' as TabKey, label: 'Cloud image', icon: Download, count: cloudImages.value.length },
  { key: 'local' as TabKey, label: 'Local image', icon: HardDrive, count: images.value.length },
  { key: 'compose' as TabKey, label: 'Docker Compose', icon: Network, count: composeProjects.value.length },
  { key: 'network' as TabKey, label: 'Network', icon: Network, count: networks.value.length },
  { key: 'volume' as TabKey, label: 'Volume', icon: HardDrive, count: volumes.value.length },
  { key: 'repository' as TabKey, label: 'Repository', icon: Package, count: registries.value.length },
  { key: 'settings' as TabKey, label: 'Settings', icon: Layers },
])

const serverVersion = computed(() => {
  const version = dockerStatus.value.version || {}
  return version?.Server?.Version || version?.Client?.Version || ''
})

const overviewCards = computed(() => [
  {
    label: 'Containers',
    value: `${overview.value.containers_running} / ${overview.value.containers}`,
    hint: 'running / total',
    icon: Box,
    tone: 'bg-blue-50 text-blue-600 border-blue-200',
  },
  {
    label: 'Space used',
    value: overview.value.space_text?.containers || '0B',
    hint: 'the containers of the host',
    icon: HardDrive,
    tone: 'bg-indigo-50 text-indigo-600 border-indigo-200',
  },
  {
    label: 'Compose',
    value: overview.value.compose_projects ?? 0,
    hint: 'Docker Compose projects',
    icon: Network,
    tone: 'bg-violet-50 text-violet-600 border-violet-200',
  },
  {
    label: 'Docker Compose Projects',
    value: overview.value.compose_projects ?? 0,
    hint: 'projects of the host',
    icon: Package,
    tone: 'bg-violet-50 text-violet-600 border-violet-200',
  },
  {
    label: 'Images',
    value: overview.value.images ?? 0,
    hint: 'local images',
    icon: Layers,
    tone: 'bg-sky-50 text-sky-600 border-sky-200',
  },
  {
    label: 'Space used',
    value: overview.value.space_text?.images || '0B',
    hint: 'the images of the host',
    icon: HardDrive,
    tone: 'bg-sky-50 text-sky-600 border-sky-200',
  },
  {
    label: 'Networks',
    value: overview.value.networks ?? 0,
    hint: 'networks of the host',
    icon: Network,
    tone: 'bg-emerald-50 text-emerald-600 border-emerald-200',
  },
  {
    label: 'Created networks',
    value: overview.value.networks ?? 0,
    hint: 'networks created by the panel',
    icon: Network,
    tone: 'bg-emerald-50 text-emerald-600 border-emerald-200',
  },
  {
    label: 'Volumes',
    value: overview.value.volumes ?? 0,
    hint: 'persistent volumes',
    icon: HardDrive,
    tone: 'bg-amber-50 text-amber-600 border-amber-200',
  },
  {
    label: 'Space used',
    value: overview.value.space_text?.volumes || '0B',
    hint: 'the volumes of the host',
    icon: HardDrive,
    tone: 'bg-amber-50 text-amber-600 border-amber-200',
  },
  {
    label: 'Registries',
    value: overview.value.registries ?? 0,
    hint: 'known registries',
    icon: Package,
    tone: 'bg-rose-50 text-rose-600 border-rose-200',
  },
  {
    label: 'Configured repositories',
    value: overview.value.registries ?? 0,
    hint: 'repositories of the panel',
    icon: Package,
    tone: 'bg-rose-50 text-rose-600 border-rose-200',
  },
])

const engineFacts = computed(() => {
  const info = dockerStatus.value.info || {}
  return [
    { label: 'Version', value: serverVersion.value || '-' },
    { label: 'Storage driver', value: info.Driver || '-' },
    { label: 'Root of the daemon', value: info.DockerRootDir || '/var/lib/docker' },
    {
      label: 'Processors',
      value: info.NCPU ? `${info.NCPU} CPU${info.NCPU > 1 ? 's' : ''}` : '-',
    },
  ]
})

const filteredContainers = computed(() => {
  let list = containers.value
  if (containerFilter.value === 'running') {
    list = list.filter((c) => c.state === 'running')
  } else if (containerFilter.value === 'stopped') {
    list = list.filter((c) => c.state !== 'running')
  } else if (containerFilter.value === 'paused') {
    list = list.filter((c) => c.state === 'paused')
  }
  const needle = containerSearch.value.trim().toLowerCase()
  if (needle) {
    list = list.filter((c) =>
      `${c.name || ''} ${c.image || ''} ${c.id || ''}`.toLowerCase().includes(needle),
    )
  }
  return list
})

const allSelected = computed(
  () =>
    filteredContainers.value.length > 0 &&
    filteredContainers.value.every((c) => selectedContainers.value.includes(c.id)),
)

const filteredImages = computed(() => {
  const needle = imageSearch.value.trim().toLowerCase()
  if (!needle) return images.value
  return images.value.filter((img) =>
    `${img.name || ''} ${img.id || ''} ${img.repository || ''}`.toLowerCase().includes(needle),
  )
})

const allImagesSelected = computed(
  () =>
    filteredImages.value.length > 0 &&
    filteredImages.value.every((img) => selectedImages.value.includes(img.id)),
)

const filteredOneClickApps = computed(() => {
  const needle = oneClickSearch.value.trim().toLowerCase()
  return oneClickApps.value.filter((app) => {
    if (oneClickCategory.value !== 'All' && app.category !== oneClickCategory.value) {
      return false
    }
    if (!needle) return true
    const haystack = `${app.name} ${app.category} ${app.description} ${app.image}`.toLowerCase()
    return haystack.includes(needle)
  })
})

const filteredCloudImages = computed(() => {
  const needle = cloudSearch.value.trim().toLowerCase()
  if (!needle) return cloudImages.value
  return cloudImages.value.filter((image) =>
    `${image.name} ${image.description}`.toLowerCase().includes(needle),
  )
})

function stateTone(state: string) {
  if (state === 'running') return 'bg-emerald-50 text-emerald-700'
  if (state === 'paused') return 'bg-amber-50 text-amber-700'
  if (state === 'exited' || state === 'created' || state === 'dead') {
    return 'bg-slate-100 text-slate-600'
  }
  return 'bg-slate-100 text-slate-500'
}

function stateDot(state: string) {
  if (state === 'running') return 'bg-emerald-500'
  if (state === 'paused') return 'bg-amber-500'
  return 'bg-slate-400'
}

async function copyText(text: string) {
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    notice.value = 'Copied to the clipboard.'
    setTimeout(() => (notice.value = ''), 2500)
  } catch {
    /* the browser refused the clipboard */
  }
}

function fail(err: any, fallback: string) {
  error.value = err?.data?.detail || err?.message || fallback
}

// --- The data of the host --------------------------------------------------

async function loadStatus() {
  try {
    dockerStatus.value = await apiFetch<any>('/docker/status')
  } catch (err: any) {
    console.error(err)
  }
}

async function loadOverview() {
  try {
    overview.value = await apiFetch<any>('/docker/overview')
  } catch (err: any) {
    console.error(err)
  }
}

async function loadContainers() {
  try {
    const res = await apiFetch<any>('/docker/containers/list')
    containers.value = res.containers || []
  } catch (err: any) {
    console.error(err)
  }
}

async function loadImages() {
  try {
    const res = await apiFetch<any>('/docker/images')
    images.value = res.images || []
  } catch (err: any) {
    console.error(err)
  }
}

async function loadNetworks() {
  try {
    const res = await apiFetch<any>('/docker/networks')
    networks.value = res.networks || []
  } catch (err: any) {
    console.error(err)
  }
}

async function loadVolumes() {
  try {
    const res = await apiFetch<any>('/docker/volumes')
    volumes.value = res.volumes || []
  } catch (err: any) {
    console.error(err)
  }
}

async function loadCompose() {
  try {
    const res = await apiFetch<any>('/docker/compose')
    composeProjects.value = res.projects || []
  } catch (err: any) {
    console.error(err)
  }
}

async function loadRegistries() {
  try {
    registries.value = await apiFetch<any[]>('/docker/registries') || []
  } catch (err: any) {
    console.error(err)
  }
}

async function loadOneClick() {
  try {
    const res = await apiFetch<any>('/docker/one-click')
    oneClickApps.value = res.apps || []
    oneClickCategories.value = ['All', ...(res.categories || [])]
    if (!oneClickCategories.value.includes(oneClickCategory.value)) {
      oneClickCategory.value = 'All'
    }
  } catch (err: any) {
    console.error(err)
  }
}

async function loadCloudImages() {
  try {
    const res = await apiFetch<any>('/docker/cloud-images')
    cloudImages.value = res.images || []
  } catch (err: any) {
    console.error(err)
  }
}

async function loadSettings() {
  try {
    const res = await apiFetch<any>('/docker/settings')
    settingsForm.value = { ...settingsForm.value, ...res }
  } catch (err: any) {
    console.error(err)
  }
}

async function loadDaemonLogs() {
  try {
    const res = await apiFetch<any>('/docker/logs?lines=200')
    daemonLogs.value = res.logs || ''
  } catch (err: any) {
    console.error(err)
  }
}

async function refreshAll() {
  loading.value = true
  try {
    await Promise.all([
      loadStatus(),
      loadOverview(),
      loadContainers(),
      loadImages(),
      loadNetworks(),
      loadVolumes(),
      loadCompose(),
      loadRegistries(),
      loadOneClick(),
      loadCloudImages(),
      loadSettings(),
    ])
  } catch (err: any) {
    fail(err, 'Failed to refresh the Docker data.')
  } finally {
    loading.value = false
  }
}

// --- The engine ------------------------------------------------------------

async function installDocker() {
  busy.value = 'install'
  error.value = ''
  try {
    await apiFetch('/docker/install', { method: 'POST' })
    notice.value = 'The Docker engine has been installed.'
    await refreshAll()
  } catch (err: any) {
    fail(err, 'Failed to install the Docker engine.')
  } finally {
    busy.value = ''
  }
}

async function controlService(action: string) {
  busy.value = 'service'
  error.value = ''
  try {
    await apiFetch(`/docker/service/${action}`, { method: 'POST' })
    notice.value = `The Docker engine has been ${action}ed.`
    await refreshAll()
  } catch (err: any) {
    fail(err, `Failed to ${action} the Docker engine.`)
  } finally {
    busy.value = ''
  }
}

// --- The containers --------------------------------------------------------

async function controlContainer(id: string, action: string) {
  busy.value = `container_${id}`
  error.value = ''
  try {
    await apiFetch(`/docker/containers/${id}/${action}`, { method: 'POST' })
    notice.value = `The container has been ${action}ed.`
    await loadContainers()
    await loadOverview()
  } catch (err: any) {
    fail(err, `Failed to ${action} the container.`)
  } finally {
    busy.value = ''
  }
}

async function removeContainer(container: any) {
  if (!confirm(`Delete the container "${container.name}"? The data of its volumes is kept.`)) return
  busy.value = `container_${container.id}`
  try {
    await apiFetch(`/docker/containers/${container.id}/rm?force=true`, { method: 'POST' })
    notice.value = `The container "${container.name}" has been deleted.`
    selectedContainers.value = selectedContainers.value.filter((id) => id !== container.id)
    await loadContainers()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to delete the container.')
  } finally {
    busy.value = ''
  }
}

async function batchDeleteContainers() {
  if (!selectedContainers.value.length) return
  if (!confirm(`Delete ${selectedContainers.value.length} container(s)?`)) return
  busy.value = 'batch_delete'
  try {
    const res = await apiFetch<any>('/docker/containers/batch-delete', {
      method: 'POST',
      body: { container_ids: selectedContainers.value, force: true },
    })
    const removed = (res.removed || []).length
    const failed = (res.failed || []).length
    notice.value = failed
      ? `${removed} container(s) have been deleted, ${failed} refused.`
      : `${removed} container(s) have been deleted.`
    selectedContainers.value = []
    await loadContainers()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to delete the containers.')
  } finally {
    busy.value = ''
  }
}

function toggleAllContainers() {
  if (allSelected.value) {
    selectedContainers.value = selectedContainers.value.filter(
      (id) => !filteredContainers.value.some((c) => c.id === id),
    )
  } else {
    const known = new Set(selectedContainers.value)
    for (const container of filteredContainers.value) known.add(container.id)
    selectedContainers.value = Array.from(known)
  }
}

function openNoteEditor(container: any) {
  noteTarget.value = container
  noteText.value = container.note || ''
  showNoteModal.value = true
}

async function submitNote() {
  if (!noteTarget.value) return
  busy.value = 'note'
  try {
    await apiFetch(`/docker/containers/${noteTarget.value.id}/note`, {
      method: 'PUT',
      body: { note: noteText.value },
    })
    notice.value = 'The note of the container has been saved.'
    showNoteModal.value = false
    await loadContainers()
  } catch (err: any) {
    fail(err, 'Failed to save the note.')
  } finally {
    busy.value = ''
  }
}

async function openLogs(container: any) {
  selectedContainer.value = container
  activeLogsContent.value = ''
  showLogsModal.value = true
  await refreshLogs()
}

async function refreshLogs() {
  if (!selectedContainer.value) return
  logsLoading.value = true
  try {
    const res = await apiFetch<any>(
      `/docker/containers/${selectedContainer.value.id}/logs?tail=${logTailCount.value}`,
    )
    activeLogsContent.value = res.logs || ''
  } catch (err: any) {
    activeLogsContent.value = `Failed to read the log: ${err?.data?.detail || err?.message}`
  } finally {
    logsLoading.value = false
  }
}

async function clearContainerLog(container: any) {
  if (!container) return
  busy.value = `clear_${container.id}`
  try {
    await apiFetch(`/docker/containers/${container.id}/clear-logs`, { method: 'POST' })
    notice.value = 'The log of the container has been cleared.'
    if (showLogsModal.value && selectedContainer.value?.id === container.id) {
      await refreshLogs()
    }
  } catch (err: any) {
    fail(err, 'Failed to clear the log of the container.')
  } finally {
    busy.value = ''
  }
}

async function openInspect(container: any) {
  selectedContainer.value = container
  inspectData.value = { loading: true }
  showInspectModal.value = true
  try {
    inspectData.value = await apiFetch<any>(`/docker/containers/${container.id}/inspect`)
  } catch (err: any) {
    inspectData.value = { error: err?.data?.detail || err?.message }
  }
}

// --- The creation of a container -------------------------------------------

function openCreateContainer(image = '') {
  createMode.value = 'manual'
  createForm.value = {
    image,
    name: '',
    command: '',
    entrypoint: '',
    ports: [],
    envs: [],
    volumes: [],
    network: '',
    restart_policy: settingsForm.value.docker_default_restart_policy || 'unless-stopped',
    working_dir: '',
    user: '',
    hostname: '',
    memory_limit: '',
    cpus: '',
    log_driver: '',
    log_max_size: settingsForm.value.docker_log_max_size || '',
    log_max_file: settingsForm.value.docker_log_max_file || '',
    note: '',
    privileged: false,
  }
  showCreateModal.value = true
}

function addPort() {
  createForm.value.ports.push({ host: '', container: '', protocol: 'tcp' })
}

function addEnv() {
  createForm.value.envs.push({ key: '', value: '' })
}

function addVolume() {
  createForm.value.volumes.push({ source: '', target: '' })
}

/**
 * Read the pieces of a command of the Docker daemon.
 *
 * The command of the operator is not handed to the shell - the panel reads
 * the image, the name, the ports and the volumes of the command and builds
 * the container from them.
 */
function readCommand() {
  const raw = createForm.value.command.trim()
  if (!raw) return
  const tokens = raw.match(/(?:[^\s"']+|"[^"]*"|'[^']*')+/g) || []
  const clean = tokens.map((token) => token.replace(/^["']|["']$/g, ''))
  let image = ''
  const ports: any[] = []
  const envs: any[] = []
  const volumes: any[] = []
  for (let index = 0; index < clean.length; index += 1) {
    const token = clean[index]
    if (token === '--name' && clean[index + 1]) {
      createForm.value.name = clean[index + 1]
      index += 1
    } else if (token.startsWith('--name=')) {
      createForm.value.name = token.slice(7)
    } else if ((token === '-p' || token === '--publish') && clean[index + 1]) {
      ports.push({ host: '', container: clean[index + 1], protocol: 'tcp' })
      index += 1
    } else if (token.startsWith('--publish=')) {
      ports.push({ host: '', container: token.slice(10), protocol: 'tcp' })
    } else if ((token === '-e' || token === '--env') && clean[index + 1]) {
      const [key, ...rest] = clean[index + 1].split('=')
      envs.push({ key, value: rest.join('=') })
      index += 1
    } else if (token.startsWith('--env=')) {
      const [key, ...rest] = token.slice(6).split('=')
      envs.push({ key, value: rest.join('=') })
    } else if ((token === '-v' || token === '--volume') && clean[index + 1]) {
      const [source, target] = clean[index + 1].split(':')
      volumes.push({ source, target: target || '' })
      index += 1
    } else if (token.startsWith('--volume=')) {
      const [source, target] = token.slice(9).split(':')
      volumes.push({ source, target: target || '' })
    } else if (token === '--restart' && clean[index + 1]) {
      createForm.value.restart_policy = clean[index + 1]
      index += 1
    } else if (token.startsWith('--restart=')) {
      createForm.value.restart_policy = token.slice(10)
    } else if (token === '--network' && clean[index + 1]) {
      createForm.value.network = clean[index + 1]
      index += 1
    } else if (!token.startsWith('-') && !image) {
      image = token
    }
  }
  if (image) createForm.value.image = image
  if (ports.length) createForm.value.ports = ports
  if (envs.length) createForm.value.envs = envs
  if (volumes.length) createForm.value.volumes = volumes
}

async function submitCreateContainer() {
  if (createMode.value === 'command') readCommand()
  if (!createForm.value.image) {
    error.value = 'The image of the container is required.'
    return
  }
  busy.value = 'create'
  error.value = ''
  try {
    const ports = createForm.value.ports
      .filter((port: any) => port.host && port.container)
      .map((port: any) => `${port.host}:${port.container}/${port.protocol}`)
    const env: Record<string, string> = {}
    for (const item of createForm.value.envs) {
      if (item.key.trim()) env[item.key.trim()] = item.value
    }
    const volumes = createForm.value.volumes
      .filter((item: any) => item.source && item.target)
      .map((item: any) => `${item.source}:${item.target}`)

    await apiFetch('/docker/containers', {
      method: 'POST',
      body: {
        name: createForm.value.name.trim(),
        image: createForm.value.image.trim(),
        command: createForm.value.command.trim() && createMode.value === 'manual' ? createForm.value.command.trim() : '',
        entrypoint: createForm.value.entrypoint.trim(),
        ports,
        env,
        volumes,
        network: createForm.value.network,
        restart_policy: createForm.value.restart_policy,
        working_dir: createForm.value.working_dir.trim(),
        user: createForm.value.user.trim(),
        hostname: createForm.value.hostname.trim(),
        memory_limit: createForm.value.memory_limit.trim(),
        cpus: createForm.value.cpus.trim(),
        log_driver: createForm.value.log_driver,
        log_max_size: createForm.value.log_max_size.trim(),
        log_max_file: createForm.value.log_max_file.trim(),
        note: createForm.value.note.trim(),
        privileged: createForm.value.privileged,
      },
    })
    notice.value = 'The container has been created.'
    showCreateModal.value = false
    await loadContainers()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to create the container.')
  } finally {
    busy.value = ''
  }
}

// --- The store of the applications -----------------------------------------

function openInstallApp(app: any) {
  selectedApp.value = app
  installForm.value = {
    name: app.slug,
    ports: (app.ports || []).join('\n'),
    env: { ...(app.env || {}) },
    volumes: (app.volumes || []).join('\n'),
  }
  showInstallAppModal.value = true
}

async function submitInstallApp() {
  if (!selectedApp.value) return
  busy.value = 'install_app'
  error.value = ''
  try {
    await apiFetch('/docker/one-click/install', {
      method: 'POST',
      body: {
        slug: selectedApp.value.slug,
        name: installForm.value.name.trim(),
        ports: installForm.value.ports.split('\n').map((item: string) => item.trim()).filter(Boolean),
        env: installForm.value.env,
        volumes: installForm.value.volumes.split('\n').map((item: string) => item.trim()).filter(Boolean),
      },
    })
    notice.value = `The application "${selectedApp.value.name}" has been installed.`
    showInstallAppModal.value = false
    activeTab.value = 'container'
    await loadContainers()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to install the application.')
  } finally {
    busy.value = ''
  }
}

async function updateAppList() {
  busy.value = 'app_list'
  try {
    await loadOneClick()
    notice.value = 'The list of the applications has been updated.'
  } finally {
    busy.value = ''
  }
}

// --- The images ------------------------------------------------------------

function openPullImage() {
  pullImageRef.value = ''
  showPullModal.value = true
}

async function pullImage(image: string) {
  pullImageRef.value = image
  await submitPullImage()
}

async function submitPullImage() {
  if (!pullImageRef.value.trim()) return
  busy.value = 'pull'
  error.value = ''
  try {
    await apiFetch('/docker/images/pull', {
      method: 'POST',
      body: { image: pullImageRef.value.trim() },
    })
    notice.value = `The image ${pullImageRef.value.trim()} has been pulled.`
    showPullModal.value = false
    await loadImages()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to pull the image.')
  } finally {
    busy.value = ''
  }
}

async function removeImage(image: any) {
  if (!confirm(`Delete the image ${image.name}?`)) return
  busy.value = `image_${image.id}`
  try {
    await apiFetch(`/docker/images/${encodeURIComponent(image.name || image.id)}?force=true`, {
      method: 'DELETE',
    })
    notice.value = `The image ${image.name} has been deleted.`
    selectedImages.value = selectedImages.value.filter((id) => id !== image.id)
    await loadImages()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to delete the image.')
  } finally {
    busy.value = ''
  }
}

async function batchDeleteImages() {
  if (!selectedImages.value.length) return
  if (!confirm(`Delete ${selectedImages.value.length} image(s)?`)) return
  busy.value = 'batch_images'
  try {
    const targets = images.value
      .filter((image) => selectedImages.value.includes(image.id))
      .map((image) => image.name || image.id)
    const res = await apiFetch<any>('/docker/images/batch-delete', {
      method: 'POST',
      body: { image_ids: targets, force: true },
    })
    notice.value = `${(res.removed || []).length} image(s) have been deleted.`
    selectedImages.value = []
    await loadImages()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to delete the images.')
  } finally {
    busy.value = ''
  }
}

function toggleAllImages() {
  if (allImagesSelected.value) {
    selectedImages.value = selectedImages.value.filter(
      (id) => !filteredImages.value.some((image) => image.id === id),
    )
  } else {
    const known = new Set(selectedImages.value)
    for (const image of filteredImages.value) known.add(image.id)
    selectedImages.value = Array.from(known)
  }
}

function openBuildImage() {
  buildForm.value = { context_path: '', dockerfile: 'Dockerfile', tag: '' }
  showBuildModal.value = true
}

async function submitBuildImage() {
  busy.value = 'build'
  error.value = ''
  try {
    await apiFetch('/docker/images/build', {
      method: 'POST',
      body: {
        context_path: buildForm.value.context_path.trim(),
        dockerfile: buildForm.value.dockerfile.trim() || 'Dockerfile',
        tag: buildForm.value.tag.trim(),
      },
    })
    notice.value = `The image ${buildForm.value.tag.trim()} has been built.`
    showBuildModal.value = false
    await loadImages()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to build the image.')
  } finally {
    busy.value = ''
  }
}

function openImportImage() {
  importForm.value = { archive_path: '', repository: '', tag: 'latest' }
  showImportModal.value = true
}

async function submitImportImage() {
  busy.value = 'import'
  error.value = ''
  try {
    await apiFetch('/docker/images/import', {
      method: 'POST',
      body: {
        archive_path: importForm.value.archive_path.trim(),
        repository: importForm.value.repository.trim(),
        tag: importForm.value.tag.trim() || 'latest',
      },
    })
    notice.value = 'The image has been imported.'
    showImportModal.value = false
    await loadImages()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to import the image.')
  } finally {
    busy.value = ''
  }
}

// --- The compose projects --------------------------------------------------

function loadComposeSample(kind: string) {
  if (kind === 'nginx_redis') {
    composeProject.value = 'web-cache-stack'
    composeYaml.value = `services:
  web:
    image: nginx:alpine
    ports:
      - "8080:80"
    restart: unless-stopped

  cache:
    image: redis:7-alpine
    restart: unless-stopped
    volumes:
      - redis_data:/data

volumes:
  redis_data:
`
  } else {
    composeProject.value = 'wp-stack'
    composeYaml.value = `services:
  db:
    image: mariadb:11
    restart: unless-stopped
    environment:
      MARIADB_ROOT_PASSWORD: SecureWpRootPassword123!
      MARIADB_DATABASE: wordpress
    volumes:
      - db_data:/var/lib/mysql

  wordpress:
    depends_on:
      - db
    image: wordpress:latest
    restart: unless-stopped
    ports:
      - "8090:80"
    environment:
      WORDPRESS_DB_HOST: db:3306
      WORDPRESS_DB_USER: wp_user
      WORDPRESS_DB_PASSWORD: SecureWpUserPassword123!
      WORDPRESS_DB_NAME: wordpress
    volumes:
      - wp_data:/var/www/html

volumes:
  db_data:
  wp_data:
`
  }
}

async function deployCompose() {
  if (!composeProject.value || !composeYaml.value) return
  busy.value = 'compose'
  error.value = ''
  composeOutput.value = 'The project is being deployed…'
  try {
    const res = await apiFetch<any>('/docker/compose/deploy', {
      method: 'POST',
      body: { project_name: composeProject.value.trim(), compose_yaml: composeYaml.value },
    })
    composeOutput.value = res.output || 'The project has been deployed.'
    notice.value = `The project "${composeProject.value}" has been deployed.`
    await loadCompose()
    await loadContainers()
    await loadOverview()
  } catch (err: any) {
    composeOutput.value = `Failed: ${err?.data?.detail || err?.message}`
    fail(err, 'Failed to deploy the project.')
  } finally {
    busy.value = ''
  }
}

async function teardownCompose(name: string) {
  if (!confirm(`Stop the project "${name}" and remove its containers?`)) return
  busy.value = `compose_${name}`
  try {
    await apiFetch(`/docker/compose/down?remove_volumes=${composeRemoveVolumes.value}`, {
      method: 'POST',
      body: { project_name: name },
    })
    notice.value = `The project "${name}" has been torn down.`
    await loadCompose()
    await loadContainers()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to tear the project down.')
  } finally {
    busy.value = ''
  }
}

// --- The networks and the volumes ------------------------------------------

async function submitCreateNetwork() {
  if (!newNetworkName.value.trim()) return
  busy.value = 'network'
  try {
    await apiFetch('/docker/networks', {
      method: 'POST',
      body: { name: newNetworkName.value.trim(), driver: newNetworkDriver.value },
    })
    notice.value = `The network "${newNetworkName.value}" has been created.`
    showCreateNetworkModal.value = false
    newNetworkName.value = ''
    await loadNetworks()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to create the network.')
  } finally {
    busy.value = ''
  }
}

async function removeNetwork(name: string) {
  if (!confirm(`Delete the network "${name}"?`)) return
  busy.value = `network_${name}`
  try {
    await apiFetch(`/docker/networks/${encodeURIComponent(name)}`, { method: 'DELETE' })
    notice.value = `The network "${name}" has been deleted.`
    await loadNetworks()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to delete the network.')
  } finally {
    busy.value = ''
  }
}

async function submitCreateVolume() {
  if (!newVolumeName.value.trim()) return
  busy.value = 'volume'
  try {
    await apiFetch('/docker/volumes', {
      method: 'POST',
      body: { name: newVolumeName.value.trim(), driver: newVolumeDriver.value },
    })
    notice.value = `The volume "${newVolumeName.value}" has been created.`
    showCreateVolumeModal.value = false
    newVolumeName.value = ''
    await loadVolumes()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to create the volume.')
  } finally {
    busy.value = ''
  }
}

async function removeVolume(name: string) {
  if (!confirm(`Delete the volume "${name}"? The data in it is lost.`)) return
  busy.value = `volume_${name}`
  try {
    await apiFetch(`/docker/volumes/${encodeURIComponent(name)}`, { method: 'DELETE' })
    notice.value = `The volume "${name}" has been deleted.`
    await loadVolumes()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to delete the volume.')
  } finally {
    busy.value = ''
  }
}

// --- The repositories ------------------------------------------------------

function openRegistryEditor(registry: any = null) {
  selectedRegistry.value = registry
  registryForm.value = {
    name: registry?.name || '',
    url: registry?.url || '',
    username: registry?.username || '',
    password: '',
    is_default: registry?.is_default || false,
  }
  showRegistryModal.value = true
}

async function submitRegistry() {
  busy.value = 'registry'
  error.value = ''
  try {
    const body = {
      name: registryForm.value.name.trim(),
      url: registryForm.value.url.trim(),
      username: registryForm.value.username.trim(),
      password: registryForm.value.password,
      is_default: registryForm.value.is_default,
    }
    if (selectedRegistry.value) {
      await apiFetch(`/docker/registries/${selectedRegistry.value.id}`, { method: 'PUT', body })
    } else {
      await apiFetch('/docker/registries', { method: 'POST', body })
    }
    notice.value = 'The repository has been saved.'
    showRegistryModal.value = false
    await loadRegistries()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to save the repository.')
  } finally {
    busy.value = ''
  }
}

async function removeRegistry(registry: any) {
  if (!confirm(`Delete the repository "${registry.name}"?`)) return
  busy.value = `registry_${registry.id}`
  try {
    await apiFetch(`/docker/registries/${registry.id}`, { method: 'DELETE' })
    notice.value = `The repository "${registry.name}" has been deleted.`
    await loadRegistries()
    await loadOverview()
  } catch (err: any) {
    fail(err, 'Failed to delete the repository.')
  } finally {
    busy.value = ''
  }
}

// --- The settings ----------------------------------------------------------

async function saveSettings() {
  busy.value = 'settings'
  error.value = ''
  try {
    await apiFetch('/docker/settings', {
      method: 'PUT',
      body: {
        default_registry: settingsForm.value.docker_default_registry,
        registry_mirror: settingsForm.value.docker_registry_mirror,
        log_max_size: settingsForm.value.docker_log_max_size,
        log_max_file: settingsForm.value.docker_log_max_file,
        default_restart_policy: settingsForm.value.docker_default_restart_policy,
      },
    })
    notice.value = 'The settings have been saved.'
    await loadSettings()
  } catch (err: any) {
    fail(err, 'Failed to save the settings.')
  } finally {
    busy.value = ''
  }
}

async function runPrune() {
  if (!confirm('Remove the stopped containers, the unused images and the unused networks?')) return
  busy.value = 'prune'
  try {
    const res = await apiFetch<any>('/docker/prune', {
      method: 'POST',
      body: { all: pruneAllImages.value, volumes: pruneVolumes.value },
    })
    pruneOutput.value = res.output || 'The host has been cleaned.'
    notice.value = 'The host has been cleaned.'
    await refreshAll()
  } catch (err: any) {
    fail(err, 'Failed to clean the host.')
  } finally {
    busy.value = ''
  }
}

onMounted(async () => {
  await refreshAll()
  if (activeTab.value === 'overview') await loadDaemonLogs()
})

watch(activeTab, (tab) => {
  if (tab === 'overview') loadDaemonLogs()
  if (tab === 'compose') loadCompose()
  if (tab === 'repository') loadRegistries()
  if (tab === 'settings') loadSettings()
})
</script>
