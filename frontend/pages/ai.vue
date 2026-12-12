<template>
  <div class="bg-white rounded-lg border border-slate-200 shadow-sm flex min-h-[calc(100vh-7.5rem)] overflow-hidden text-xs">
    <!-- ===================== Left Navigation Sidebar ===================== -->
    <aside class="w-56 shrink-0 border-r border-slate-200 bg-slate-50/70 py-3 flex flex-col">
      <div class="px-4 pb-3 mb-2 border-b border-slate-200">
        <div class="flex items-center gap-2 font-bold text-slate-900 text-sm">
          <BrainCircuit class="w-4 h-4 text-emerald-600" />
          <span>AI</span>
          <span class="ml-auto px-1.5 py-0.5 rounded bg-slate-200 text-slate-600 text-[9px] font-bold">v{{ moduleVersion }}</span>
        </div>
        <p class="text-[10px] text-slate-500 mt-0.5 font-medium">Chat · Skills · Quota · Models · ChatOps · OpenCode CLI · Settings</p>
        <div class="flex items-center gap-1.5 mt-2">
          <span class="px-1.5 py-0.5 rounded bg-amber-100 text-amber-700 text-[9px] font-bold">FREE</span>
          <span class="px-1.5 py-0.5 rounded bg-slate-800 text-white text-[9px] font-bold">PRO</span>
          <button
            @click="showUpgradeModal = true"
            class="ml-auto text-[10px] font-semibold text-emerald-700 hover:text-emerald-800 underline underline-offset-2"
          >Upgrade now</button>
        </div>
      </div>

      <nav class="space-y-0.5 px-2">
        <button
          v-for="item in navSections"
          :key="item.key"
          @click="switchSection(item.key)"
          :class="activeSection === item.key
            ? 'text-emerald-700 bg-emerald-50/80 border-r-2 border-emerald-600 font-semibold'
            : 'text-slate-600 hover:text-slate-900 hover:bg-slate-100'"
          class="w-full flex items-center gap-2 text-left px-2 py-2.5 transition-colors rounded-l"
        >
          <component :is="item.icon" class="w-3.5 h-3.5 shrink-0" />
          <span class="truncate">{{ item.label }}</span>
          <span
            v-if="item.key === 'skills' && installedSkills.length"
            class="ml-auto px-1.5 py-0.5 rounded-full bg-emerald-100 text-emerald-700 text-[10px] font-semibold"
          >{{ installedSkills.length }}</span>
          <span
            v-else-if="item.key === 'settings' && providers.length"
            class="ml-auto px-1.5 py-0.5 rounded-full bg-slate-200/80 text-slate-700 text-[10px] font-medium"
          >{{ providers.length }}</span>
        </button>
      </nav>

      <div class="mx-3 mt-auto pt-4 space-y-2">
        <div class="rounded border border-slate-200 bg-white p-2.5 space-y-1.5 shadow-2xs">
          <div class="flex items-center justify-between">
            <span class="text-[10px] font-medium text-slate-500">Assistant</span>
            <span class="inline-flex items-center gap-1 text-[10px] font-semibold" :class="providers.length ? 'text-emerald-600' : 'text-amber-600'">
              <span class="w-2 h-2 rounded-full" :class="providers.length ? 'bg-emerald-500' : 'bg-amber-500'"></span>
              {{ providers.length ? 'Ready' : 'No provider' }}
            </span>
          </div>
          <div class="text-[10px] text-slate-600 flex justify-between">
            <span>Provider:</span>
            <span class="font-semibold truncate max-w-[110px]">{{ activeProviderName }}</span>
          </div>
          <div class="text-[10px] text-slate-600 flex justify-between">
            <span>Engine:</span>
            <span class="font-semibold truncate max-w-[110px]" :class="engineStatus.running ? 'text-emerald-600' : 'text-amber-600'">
              {{ settingsForm.lightweight_mode ? 'Local llama.cpp' : 'Cloud provider' }}
            </span>
          </div>
          <div class="text-[10px] text-slate-600 flex justify-between">
            <span>Skills:</span>
            <span class="font-semibold">{{ installedSkills.length }} installed</span>
          </div>
        </div>
        <button
          @click="loadAll"
          :disabled="busy === 'load'"
          class="w-full flex items-center justify-center gap-1.5 rounded border bg-white py-1.5 px-2 text-[11px] font-medium text-slate-600 border-slate-200 hover:bg-slate-50 disabled:opacity-50"
        >
          <RefreshCw class="w-3 h-3" />
          <span>Refresh</span>
        </button>
      </div>
    </aside>

    <!-- ===================== Main Content Area ===================== -->
    <div class="flex-1 flex flex-col min-w-0">
      <!-- Top Action Bar -->
      <div class="flex flex-wrap items-start justify-between gap-3 px-5 py-3 border-b border-slate-200">
        <div>
          <div class="flex items-center gap-2">
            <h1 class="text-sm font-bold text-slate-900">{{ sectionTitle }}</h1>
            <span class="px-2 py-0.5 rounded bg-slate-100 text-slate-600 text-[10px] font-semibold">v{{ moduleVersion }}</span>
            <span class="px-2 py-0.5 rounded bg-amber-100 text-amber-700 text-[10px] font-bold">FREE</span>
            <span class="px-2 py-0.5 rounded bg-slate-800 text-white text-[10px] font-bold">PRO</span>
            <span
              v-if="activeSection === 'chat' && settingsForm.lightweight_mode"
              class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-emerald-50 text-emerald-700 border border-emerald-200 text-[10px] font-semibold"
              title="Lightweight AI Mode: every answer comes from the llama.cpp engine running on this server."
            >
              <Cpu class="w-3 h-3" />
              <span>Local engine</span>
            </span>
            <span
              v-if="activeSection === 'chat' && settingsForm.agentic_mode"
              class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-violet-50 text-violet-700 border border-violet-200 text-[10px] font-semibold"
              :title="agentStatus.running
                ? 'Full Agentic Mode: the OpenCode CLI agent answers with its own tools.'
                : 'Full Agentic Mode: the agent is stopped and is started automatically when you send a message.'"
            >
              <TerminalSquare class="w-3 h-3" />
              <span>Agentic</span>
              <span
                v-if="!agentStatus.running"
                class="px-1 rounded bg-amber-100 text-amber-700 text-[9px] font-bold uppercase"
              >starts on demand</span>
            </span>
          </div>
          <p class="text-[11px] text-slate-500 mt-0.5">{{ sectionSubtitle }}</p>
        </div>

        <div class="flex items-center gap-2">
          <select v-if="activeSection === 'chat'" v-model="selectedProviderId" class="np-input w-40">
            <option :value="null">Auto provider</option>
            <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }}</option>
          </select>
          <select v-if="activeSection === 'chat'" v-model="selectedModel" class="np-input w-44">
            <option value="">Default model</option>
            <option v-for="m in availableModels" :key="m" :value="m">{{ m }}</option>
          </select>
          <select
            v-if="activeSection === 'chat'"
            v-model="chatType"
            class="np-input w-36"
            title="Session type. Website sessions unlock the aaPanel Site Design skill."
          >
            <option value="general">General</option>
            <option value="website">Website</option>
          </select>
          <button
            @click="showUpgradeModal = true"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold text-white bg-slate-800 hover:bg-slate-900 rounded transition-colors"
          >
            <Crown class="w-3.5 h-3.5" />
            <span>Upgrade now</span>
          </button>
        </div>
      </div>

      <div v-if="error" class="mx-5 mt-3 rounded border border-rose-200 bg-rose-50 px-3 py-2 text-[11px] text-rose-700 font-medium">
        {{ error }}
      </div>

      <!-- ============================== CHAT ============================== -->
      <div v-if="activeSection === 'chat'" class="flex-1 flex min-h-0">
        <!-- Chat History -->
        <div class="w-60 shrink-0 border-r border-slate-200 bg-slate-50/50 flex flex-col min-h-0">
          <div class="p-3 border-b border-slate-200">
            <button @click="newChat" class="np-btn-primary w-full justify-center">
              <Plus class="w-3.5 h-3.5" />
              <span>New Chat</span>
            </button>
          </div>
          <div class="flex-1 overflow-y-auto p-2 space-y-0.5">
            <div class="px-2 pt-1 pb-2 text-[10px] font-bold uppercase tracking-wide text-slate-400">Chat History</div>
            <div
              v-for="c in conversations"
              :key="c.id"
              class="group flex items-center gap-1.5 px-2 py-2 rounded cursor-pointer transition-colors"
              :class="currentConversationId === c.id ? 'bg-emerald-50 text-emerald-800' : 'text-slate-600 hover:bg-slate-100'"
              @click="selectConversation(c.id)"
            >
              <MessageSquare class="w-3.5 h-3.5 shrink-0 opacity-70" />
              <span class="truncate flex-1 text-[11px]">{{ c.title }}</span>
              <button
                @click.stop="deleteConversation(c.id)"
                class="opacity-0 group-hover:opacity-100 text-slate-400 hover:text-rose-600 transition-opacity"
                title="Delete chat"
              >
                <Trash2 class="w-3 h-3" />
              </button>
            </div>
            <div v-if="!conversations.length" class="px-2 py-4 text-[11px] text-slate-400 text-center">
              No chats yet. Start a new one.
            </div>
          </div>
        </div>

        <!-- Chat Thread -->
        <div class="flex-1 flex flex-col min-w-0 min-h-0">
          <div class="flex-1 overflow-y-auto p-5 space-y-4">
            <!-- Empty state -->
            <div v-if="!messages.length" class="h-full flex flex-col items-center justify-center text-center py-10">
              <div class="w-12 h-12 rounded-2xl bg-emerald-50 border border-emerald-200 flex items-center justify-center mb-3">
                <Sparkles class="w-6 h-6 text-emerald-600" />
              </div>
              <h2 class="text-base font-bold text-slate-900">AI Assistant</h2>
              <p class="text-xs text-slate-500 mt-1">Hi, How can I help you?</p>

              <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2 mt-6 w-full max-w-3xl">
                <button
                  v-for="prompt in suggestedPrompts"
                  :key="prompt"
                  @click="usePrompt(prompt)"
                  class="text-left px-3 py-2.5 rounded-lg border border-slate-200 bg-white hover:border-emerald-300 hover:bg-emerald-50/40 transition-colors shadow-2xs"
                >
                  <span class="text-[11px] text-slate-700 leading-snug">{{ prompt }}</span>
                </button>
              </div>
            </div>

            <!-- Messages -->
            <div v-else class="space-y-4 max-w-4xl">
              <div
                v-for="m in messages"
                :key="m.id"
                class="flex gap-2.5"
                :class="m.role === 'user' ? 'justify-end' : 'justify-start'"
              >
                <div
                  v-if="m.role !== 'user'"
                  class="w-6 h-6 rounded-lg bg-emerald-50 border border-emerald-200 flex items-center justify-center shrink-0 mt-0.5"
                >
                  <Sparkles class="w-3 h-3 text-emerald-600" />
                </div>
                <div
                  class="rounded-lg px-3 py-2 max-w-[80%] leading-relaxed whitespace-pre-wrap break-words"
                  :class="m.role === 'user'
                    ? 'bg-emerald-600 text-white'
                    : 'bg-slate-50 border border-slate-200 text-slate-800'"
                >
                  <div class="whitespace-pre-wrap break-words">{{ m.content }}</div>
                  <div v-if="m.attachments && m.attachments.length" class="flex flex-wrap gap-1.5 mt-2">
                    <span
                      v-for="att in m.attachments"
                      :key="att.id"
                      class="inline-flex items-center gap-1 rounded bg-white/20 px-1.5 py-0.5 text-[10px] font-medium"
                    >
                      <Image v-if="att.kind === 'image'" class="w-3 h-3" />
                      <FileText v-else class="w-3 h-3" />
                      <span class="max-w-[160px] truncate">{{ att.name }}</span>
                      <span class="opacity-70">{{ att.size_text }}</span>
                    </span>
                  </div>
                </div>
              </div>

              <div v-if="sending" class="flex gap-2.5 items-center text-slate-400 text-[11px]">
                <div class="w-6 h-6 rounded-lg bg-emerald-50 border border-emerald-200 flex items-center justify-center shrink-0">
                  <Loader2 class="w-3 h-3 text-emerald-600 animate-spin" />
                </div>
                <span>AI Assistant is working…</span>
              </div>
            </div>
          </div>

          <!-- Composer -->
          <div class="border-t border-slate-200 p-3 space-y-2">
            <!-- Attached files -->
            <div v-if="chatAttachments.length" class="flex flex-wrap gap-1.5">
              <span
                v-for="att in chatAttachments"
                :key="att.id"
                class="inline-flex items-center gap-1 rounded-md border border-emerald-200 bg-emerald-50 px-2 py-1 text-[10px] text-emerald-800"
              >
                <Image v-if="att.kind === 'image'" class="w-3 h-3" />
                <FileText v-else class="w-3 h-3" />
                <span class="max-w-[180px] truncate font-medium">{{ att.name }}</span>
                <span class="text-emerald-600">{{ att.size_text }}</span>
                <button type="button" class="text-emerald-600 hover:text-rose-600" title="Remove" @click="removeChatAttachment(att)">
                  <X class="w-3 h-3" />
                </button>
              </span>
            </div>
            <div class="flex items-end gap-2">
              <input
                ref="chatFileInput"
                type="file"
                multiple
                class="hidden"
                :accept="attachmentAccept"
                @change="onChatFiles"
              />
              <button
                type="button"
                class="np-btn-secondary h-auto py-2.5"
                title="Attach an image, a PDF or a text file"
                :disabled="uploadingChat || sending || chatAttachments.length >= maxAttachments"
                @click="chatFileInput?.click()"
              >
                <Loader2 v-if="uploadingChat" class="w-3.5 h-3.5 animate-spin" />
                <Paperclip v-else class="w-3.5 h-3.5" />
              </button>
              <textarea
                v-model="chatInput"
                @keydown.enter.exact.prevent="sendMessage"
                @paste="onChatPaste"
                rows="2"
                placeholder="Ask the AI Assistant about your server… (Enter to send)"
                class="np-input resize-none leading-relaxed"
              ></textarea>
              <button
                @click="sendMessage"
                :disabled="sending || uploadingChat || (!chatInput.trim() && !chatAttachments.length)"
                class="np-btn-primary h-auto py-2.5"
              >
                <Loader2 v-if="sending" class="w-3.5 h-3.5 animate-spin" />
                <Send v-else class="w-3.5 h-3.5" />
                <span>Send</span>
              </button>
            </div>
            <!-- Disclaimer -->
            <p class="text-[10px] text-slate-400 leading-relaxed border-t border-slate-100 pt-2">
              {{ disclaimer }}
            </p>
          </div>
        </div>
      </div>

      <!-- ============================= SKILLS ============================= -->
      <div v-else-if="activeSection === 'skills'" class="flex-1 overflow-y-auto p-5 space-y-4">
        <div class="flex items-center justify-between">
          <div>
            <h2 class="text-xs font-bold text-slate-900">Installed Skill Packs</h2>
            <p class="text-[11px] text-slate-500 mt-0.5">
              A skill is a playbook the assistant follows when your request matches it.
            </p>
          </div>
          <button @click="showImportModal = true" class="np-btn-primary">
            <Download class="w-3.5 h-3.5" />
            <span>Import Skill Pack</span>
          </button>
        </div>

        <div v-if="!installedSkills.length" class="np-card p-6 text-center text-slate-500 text-[11px]">
          No skill packs installed. Use <span class="font-semibold">Import Skill Pack</span> to add one.
        </div>

        <div class="grid grid-cols-1 lg:grid-cols-2 gap-3">
          <div v-for="skill in installedSkills" :key="skill.id" class="np-card p-3.5 flex flex-col gap-2">
            <div class="flex items-start justify-between gap-2">
              <div class="flex items-center gap-2">
                <BookOpen class="w-3.5 h-3.5 text-emerald-600" />
                <span class="text-[12px] font-bold text-slate-900">{{ skill.name }}</span>
              </div>
              <div class="flex items-center gap-1.5">
                <button
                  @click="toggleSkill(skill)"
                  class="relative w-8 h-4 rounded-full transition-colors"
                  :class="skill.is_enabled ? 'bg-emerald-500' : 'bg-slate-300'"
                  :title="skill.is_enabled ? 'Disable skill' : 'Enable skill'"
                >
                  <span
                    class="absolute top-0.5 w-3 h-3 rounded-full bg-white transition-all"
                    :class="skill.is_enabled ? 'left-4' : 'left-0.5'"
                  ></span>
                </button>
                <button @click="removeSkill(skill)" class="text-slate-400 hover:text-rose-600" title="Remove skill">
                  <Trash2 class="w-3.5 h-3.5" />
                </button>
              </div>
            </div>
            <p class="text-[11px] text-slate-600 leading-relaxed">{{ skill.description }}</p>
            <div>
              <div class="text-[10px] font-semibold uppercase tracking-wide text-slate-400 mb-1">Trigger keywords</div>
              <div class="flex flex-wrap gap-1">
                <span
                  v-for="kw in skill.trigger_keywords"
                  :key="kw"
                  class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 text-[10px] font-medium"
                >{{ kw }}</span>
                <span v-if="!skill.trigger_keywords?.length" class="text-[10px] text-slate-400">None</span>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- ============================= QUOTA ============================= -->
      <div v-else-if="activeSection === 'quota'" class="flex-1 overflow-y-auto p-5 space-y-4">
        <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
          <div class="np-card p-4 space-y-2">
            <div class="flex items-center justify-between">
              <span class="text-[11px] font-bold text-slate-800">Input tokens</span>
              <ArrowUp class="w-3.5 h-3.5 text-emerald-600" />
            </div>
            <div class="text-xl font-bold text-slate-900">{{ formatNumber(quota.usage?.input_tokens || 0) }}</div>
            <div class="text-[10px] text-slate-500">Limit: {{ quota.limits?.input_tokens ? formatNumber(quota.limits.input_tokens) : 'Unlimited' }}</div>
            <div class="h-1.5 rounded-full bg-slate-100 overflow-hidden">
              <div class="h-full bg-emerald-500" :style="{ width: `${quota.percent?.input_tokens || 0}%` }"></div>
            </div>
          </div>
          <div class="np-card p-4 space-y-2">
            <div class="flex items-center justify-between">
              <span class="text-[11px] font-bold text-slate-800">Output tokens</span>
              <ArrowUp class="w-3.5 h-3.5 text-emerald-600 rotate-90" />
            </div>
            <div class="text-xl font-bold text-slate-900">{{ formatNumber(quota.usage?.output_tokens || 0) }}</div>
            <div class="text-[10px] text-slate-500">Limit: {{ quota.limits?.output_tokens ? formatNumber(quota.limits.output_tokens) : 'Unlimited' }}</div>
            <div class="h-1.5 rounded-full bg-slate-100 overflow-hidden">
              <div class="h-full bg-emerald-500" :style="{ width: `${quota.percent?.output_tokens || 0}%` }"></div>
            </div>
          </div>
          <div class="np-card p-4 space-y-2">
            <div class="flex items-center justify-between">
              <span class="text-[11px] font-bold text-slate-800">Requests</span>
              <MessageSquare class="w-3.5 h-3.5 text-emerald-600" />
            </div>
            <div class="text-xl font-bold text-slate-900">{{ formatNumber(quota.usage?.requests || 0) }}</div>
            <div class="text-[10px] text-slate-500">Limit: {{ quota.limits?.requests ? formatNumber(quota.limits.requests) : 'Unlimited' }}</div>
            <div class="h-1.5 rounded-full bg-slate-100 overflow-hidden">
              <div class="h-full bg-emerald-500" :style="{ width: `${quota.percent?.requests || 0}%` }"></div>
            </div>
          </div>
        </div>

        <div class="np-card p-4 space-y-2">
          <div class="flex items-center justify-between">
            <span class="text-[11px] font-bold text-slate-800">Quota window</span>
            <span class="text-[10px] text-slate-500">Rolling {{ quota.window_days || 30 }} day(s)</span>
          </div>
          <div class="text-[11px] text-slate-600">
            Usage is measured over the last <span class="font-semibold">{{ quota.window_days || 30 }}</span> days.
            A limit of <span class="font-semibold">0</span> means unlimited.
          </div>
          <div class="text-[11px] text-slate-600">
            Total tokens consumed: <span class="font-semibold">{{ formatNumber(quota.usage?.total_tokens || 0) }}</span>
          </div>
        </div>
      </div>

      <!-- ============================= MODELS ============================= -->
      <div v-else-if="activeSection === 'models'" class="flex-1 overflow-y-auto p-5 space-y-4">
        <!-- Local model manager -->
        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex items-center justify-between">
            <span class="flex items-center gap-2">
              <Cpu class="w-3.5 h-3.5 text-emerald-600" />
              <span>Local Models</span>
              <span class="text-[10px] font-normal text-slate-500">{{ localModels.length }} installed</span>
            </span>
            <div class="flex items-center gap-1.5">
              <button @click="loadLocalModels" class="np-btn-secondary" title="Refresh the model list">
                <RefreshCw class="w-3.5 h-3.5" />
                <span>Refresh</span>
              </button>
              <button @click="showDownloadPanel = !showDownloadPanel" class="np-btn-primary">
                <Download class="w-3.5 h-3.5" />
                <span>Download from Hugging Face</span>
              </button>
            </div>
          </div>

          <table v-if="localModels.length" class="np-table w-full">
            <thead>
              <tr>
                <th>Model</th>
                <th>Size</th>
                <th>Alias</th>
                <th>Status</th>
                <th class="text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="model in localModels" :key="model.name">
                <td class="font-mono text-[10px] text-slate-800">{{ model.name }}</td>
                <td class="text-[10px] text-slate-600">{{ model.size_human }}</td>
                <td class="text-[10px] font-mono text-slate-600">{{ model.alias }}</td>
                <td>
                  <span
                    v-if="model.active"
                    class="px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-700 text-[9px] font-bold uppercase"
                  >Active</span>
                  <span v-else class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 text-[9px] font-bold uppercase">Installed</span>
                </td>
                <td class="text-right whitespace-nowrap">
                  <button
                    v-if="!model.active"
                    @click="activateModel(model.name)"
                    :disabled="busy === `model:${model.name}`"
                    class="np-btn-secondary"
                  >
                    <Zap class="w-3 h-3" />
                    <span>Activate</span>
                  </button>
                  <button
                    @click="removeModel(model.name)"
                    :disabled="model.active || busy === `model:${model.name}`"
                    class="np-btn-secondary ml-1"
                    :title="model.active ? 'The running model cannot be deleted' : 'Delete this model'"
                  >
                    <Trash2 class="w-3 h-3" />
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
          <div v-else class="p-6 text-center text-[11px] text-slate-500">
            No local model installed. Download one from Hugging Face to run the assistant inside this server.
          </div>

          <div class="px-4 py-2 bg-slate-50/60 border-t border-slate-100 text-[10px] text-slate-500 flex flex-wrap gap-x-4 gap-y-1">
            <span>Engine: <span class="font-semibold text-slate-700">{{ localModelEngine.alias || '—' }}</span></span>
            <span>Endpoint: <span class="font-mono">{{ localModelEngine.base_url || '—' }}</span></span>
            <span>Context: <span class="font-semibold text-slate-700">{{ formatNumber(localModelEngine.context_size) }} tok</span></span>
            <span>Threads: <span class="font-semibold text-slate-700">{{ localModelEngine.threads || '—' }}</span></span>
          </div>
        </div>

        <!-- Hugging Face downloader -->
        <div v-if="showDownloadPanel" class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex items-center justify-between">
            <span>Download from Hugging Face</span>
            <button @click="showDownloadPanel = false" class="np-btn-secondary">
              <X class="w-3.5 h-3.5" />
            </button>
          </div>
          <div class="p-4 space-y-3">
            <div class="flex gap-2">
              <input
                v-model="hfQuery"
                @keyup.enter="searchHuggingface"
                placeholder="Search GGUF models, e.g. qwen2.5-coder-7b"
                class="np-input flex-1"
              />
              <button @click="searchHuggingface" :disabled="busy === 'hf'" class="np-btn-primary">
                <Loader2 v-if="busy === 'hf'" class="w-3.5 h-3.5 animate-spin" />
                <Search v-else class="w-3.5 h-3.5" />
                <span>Search</span>
              </button>
            </div>

            <div v-if="hfResults.length" class="border border-slate-200 rounded divide-y divide-slate-100 max-h-56 overflow-y-auto">
              <button
                v-for="repo in hfResults"
                :key="repo.repo"
                @click="selectHfRepo(repo.repo)"
                class="w-full text-left px-3 py-2 hover:bg-slate-50 flex items-center gap-2"
              >
                <Package class="w-3.5 h-3.5 text-slate-400 flex-shrink-0" />
                <span class="text-[11px] font-semibold text-slate-800 truncate">{{ repo.repo }}</span>
                <span class="ml-auto text-[9px] text-slate-400 flex-shrink-0">{{ formatNumber(repo.downloads) }} downloads</span>
                <span v-if="repo.gated" class="px-1.5 py-0.5 rounded bg-amber-100 text-amber-700 text-[9px] font-bold">GATED</span>
              </button>
            </div>

            <div v-if="hfRepo" class="space-y-2">
              <div class="text-[10px] font-semibold text-slate-700">
                <Download class="w-3 h-3 inline mr-1" />
                {{ hfRepo }}
              </div>
              <div v-if="hfFiles.length" class="border border-slate-200 rounded divide-y divide-slate-100 max-h-48 overflow-y-auto">
                <div v-for="file in hfFiles" :key="file.name" class="px-3 py-1.5 flex items-center gap-2">
                  <span class="text-[10px] font-mono text-slate-700 truncate">{{ file.name }}</span>
                  <span class="text-[9px] text-slate-400 flex-shrink-0">{{ file.size ? formatNumber(Math.round(file.size / 1024 / 1024)) + ' MB' : '' }}</span>
                  <button
                    @click="startModelDownload(file.name)"
                    :disabled="busy === 'download'"
                    class="ml-auto np-btn-secondary flex-shrink-0"
                  >
                    <Download class="w-3 h-3" />
                    <span>Get</span>
                  </button>
                </div>
              </div>
              <p v-else class="text-[10px] text-slate-400">Loading the files of this repository...</p>
            </div>

            <div v-if="downloadJobs.length" class="space-y-1.5">
              <div class="text-[10px] font-semibold text-slate-700">Downloads</div>
              <div v-for="job in downloadJobs" :key="job.id" class="border border-slate-200 rounded px-3 py-2">
                <div class="flex items-center gap-2">
                  <span class="text-[10px] font-mono text-slate-700 truncate">{{ job.filename }}</span>
                  <span class="ml-auto text-[9px] font-semibold uppercase" :class="{
                    'text-emerald-600': job.status === 'completed',
                    'text-amber-600': job.status === 'downloading' || job.status === 'queued',
                    'text-rose-600': job.status === 'failed',
                    'text-slate-500': job.status === 'queued',
                  }">{{ job.status }}</span>
                </div>
                <div class="h-1 rounded bg-slate-100 mt-1.5 overflow-hidden">
                  <div class="h-full bg-emerald-500 transition-all" :style="{ width: (job.percent || 0) + '%' }" />
                </div>
                <div class="text-[9px] text-slate-500 mt-1">
                  {{ job.detail || `${job.percent || 0}%` }}
                </div>
              </div>
            </div>
          </div>
        </div>

        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex items-center justify-between">
            <span>Available Models</span>
            <span class="text-[10px] text-slate-500">{{ models.length }} provider(s)</span>
          </div>
          <div v-if="!models.length" class="p-6 text-center text-[11px] text-slate-500">
            No provider configured yet. Add one in <span class="font-semibold">Settings</span> to list models.
          </div>
          <div v-for="entry in models" :key="entry.provider_id" class="border-b border-slate-100 last:border-0">
            <div class="px-4 py-2.5 flex items-center gap-2 bg-slate-50/60">
              <span class="text-[11px] font-bold text-slate-800">{{ entry.provider }}</span>
              <span class="px-1.5 py-0.5 rounded bg-slate-200 text-slate-600 text-[9px] font-semibold uppercase">{{ entry.kind }}</span>
              <span v-if="entry.is_default" class="px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-700 text-[9px] font-bold">DEFAULT</span>
              <span v-if="!entry.is_enabled" class="px-1.5 py-0.5 rounded bg-rose-100 text-rose-700 text-[9px] font-bold">DISABLED</span>
            </div>
            <div class="px-4 py-2 flex flex-wrap gap-1.5">
              <span
                v-for="m in entry.models"
                :key="m"
                class="px-2 py-1 rounded border border-slate-200 bg-white text-[10px] font-mono text-slate-700"
              >{{ m }}</span>
              <span v-if="!entry.models.length" class="text-[10px] text-slate-400">No models reported by this provider.</span>
            </div>
          </div>
        </div>
      </div>

      <!-- ============================= CHATOPS ============================= -->
      <div v-else-if="activeSection === 'chatops'" class="flex-1 overflow-y-auto p-5 space-y-4">
        <div class="np-card p-3 flex items-center justify-between gap-3">
          <div class="flex items-center gap-2">
            <TerminalSquare class="w-4 h-4 text-emerald-600" />
            <div>
              <div class="text-[11px] font-bold text-slate-800">ChatOps</div>
              <div class="text-[10px] text-slate-500">
                {{ chatops.enabled ? 'Enabled' : 'Disabled' }} ·
                destructive actions are {{ chatops.destructive_allowed ? 'allowed' : 'blocked' }}
              </div>
            </div>
          </div>
          <button @click="loadChatops" class="np-btn-secondary">
            <RefreshCw class="w-3.5 h-3.5" />
            <span>Refresh</span>
          </button>
        </div>

        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs">Tools</div>
          <table class="np-table w-full">
            <thead>
              <tr>
                <th>Tool</th>
                <th>Description</th>
                <th>Type</th>
                <th class="text-right">Status</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="tool in chatops.tools || []" :key="tool.name">
                <td class="font-mono text-[11px] font-semibold text-slate-800">{{ tool.name }}</td>
                <td class="text-[11px] text-slate-600">{{ tool.description }}</td>
                <td>
                  <span
                    class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                    :class="tool.destructive ? 'bg-rose-100 text-rose-700' : 'bg-slate-100 text-slate-600'"
                  >{{ tool.destructive ? 'Destructive' : 'Read-only' }}</span>
                </td>
                <td class="text-right">
                  <span
                    class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                    :class="tool.available ? 'bg-emerald-100 text-emerald-700' : 'bg-slate-200 text-slate-500'"
                  >{{ tool.available ? 'Available' : 'Locked' }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="np-card p-3 space-y-2 text-[11px] text-slate-600">
          <div class="font-bold text-slate-800">How the tools are used</div>
          <ul class="list-disc pl-4 space-y-1">
            <li>
              The read-only tools report the live state of the host: the services, the containers of the
              deployments, the logs and the databases. The container list comes from the rootless engine of the
              panel, so the deployments of the panel are listed as well.
            </li>
            <li>
              The destructive tools control a service, start or stop a container of a deployment and run a
              command on the host. They are refused until <span class="font-semibold">Allow destructive
              actions</span> is switched on in the settings.
            </li>
            <li>
              A command is a program with its arguments - never a shell pipeline. The inspection commands
              (<code class="font-mono">ls</code>, <code class="font-mono">cat</code>,
              <code class="font-mono">head</code>, <code class="font-mono">tail</code>,
              <code class="font-mono">grep</code>, <code class="font-mono">find</code>,
              <code class="font-mono">ps</code>, <code class="font-mono">df</code>,
              <code class="font-mono">du</code>, <code class="font-mono">stat</code>,
              <code class="font-mono">wc</code>, <code class="font-mono">diff</code>) may only read the source
              of the applications, the workspaces of the panel and the logs. The secrets of the host and the
              environment files of an application stay outside of that boundary.
            </li>
            <li>
              A container of a deployment needs the secret files of its release. The panel writes them back
              from its own store before the container is started again, so a restart does not break the
              application.
            </li>
          </ul>
        </div>
      </div>

      <!-- ======================= OPENCODE CLI ======================= -->
      <div v-else-if="activeSection === 'cli'" class="flex-1 overflow-y-auto p-5 space-y-4">
        <!-- Cloud model gateways -->
        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex flex-wrap items-center justify-between gap-2">
            <span class="flex items-center gap-2">
              <Plug class="w-3.5 h-3.5 text-emerald-600" />
              <span>Cloud model gateways</span>
              <span
                class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                :class="connectedGatewayCount ? 'bg-emerald-100 text-emerald-700' : 'bg-slate-200 text-slate-500'"
              >{{ connectedGatewayCount }} connected</span>
              <span
                v-if="cliInfo.model"
                class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase bg-violet-100 text-violet-700"
              >Local model ready</span>
            </span>
            <div class="flex items-center gap-1.5">
              <button @click="loadAgentProviders" :disabled="busy === 'agent'" class="np-btn-secondary" title="Refresh the connected gateways">
                <RefreshCw class="w-3.5 h-3.5" />
                <span>Refresh</span>
              </button>
              <button @click="showAgentConnectForm = !showAgentConnectForm" class="np-btn-secondary">
                <Plus class="w-3.5 h-3.5" />
                <span>{{ showAgentConnectForm ? 'Close' : 'Add gateway' }}</span>
              </button>
            </div>
          </div>

          <div v-if="showAgentConnectForm" class="p-4 space-y-3 border-b border-slate-200 bg-slate-50/40">
            <p class="text-[10px] text-slate-500">
              The API key is encrypted and stored in the agent environment. It is never written to
              <span class="font-mono">opencode.json</span>.
            </p>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <label class="block">
                <span class="text-[10px] font-semibold text-slate-600">Gateway</span>
                <select v-model="connectForm.preset_id" class="np-input mt-1">
                  <option value="">Select a gateway…</option>
                  <option v-for="preset in providerPresets" :key="preset.id" :value="preset.id">
                    {{ preset.label }}{{ preset.tags?.length ? ' · ' + preset.tags.join(', ') : '' }}
                  </option>
                </select>
              </label>
              <label class="block">
                <span class="text-[10px] font-semibold text-slate-600">Panel provider</span>
                <select v-model="connectForm.provider_id" class="np-input mt-1">
                  <option :value="null">Create a new provider</option>
                  <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }}</option>
                </select>
              </label>
              <label class="block">
                <span class="text-[10px] font-semibold text-slate-600">API key</span>
                <div class="relative mt-1">
                  <input
                    v-model="connectForm.api_key"
                    :type="showApiKey ? 'text' : 'password'"
                    class="np-input pr-8"
                    placeholder="Paste the API key"
                    autocomplete="off"
                  />
                  <button
                    type="button"
                    @click="showApiKey = !showApiKey"
                    class="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600"
                    :title="showApiKey ? 'Hide API key' : 'Show API key'"
                  >
                    <EyeOff v-if="showApiKey" class="w-3.5 h-3.5" />
                    <Eye v-else class="w-3.5 h-3.5" />
                  </button>
                </div>
              </label>
              <label class="block">
                <span class="text-[10px] font-semibold text-slate-600">Base URL (optional)</span>
                <input v-model="connectForm.base_url" class="np-input mt-1 font-mono text-[10px]" placeholder="Use the gateway default" />
              </label>
              <label class="block sm:col-span-2">
                <span class="text-[10px] font-semibold text-slate-600">Models (comma separated)</span>
                <input v-model="connectForm.models" class="np-input mt-1 font-mono text-[10px]" placeholder="Use the gateway defaults" />
              </label>
            </div>
            <div class="flex flex-wrap items-center gap-2">
              <button @click="connectAgentProvider" :disabled="busy === 'agent' || !connectForm.preset_id" class="np-btn-primary">
                <Plug class="w-3.5 h-3.5" />
                <span>Connect gateway</span>
              </button>
              <span v-if="connectPreset" class="text-[10px] text-slate-500 truncate">
                {{ connectPreset.base_url || 'Custom endpoint' }} · {{ (connectPreset.models || []).length }} models ·
                {{ connectPreset.requires_key ? 'API key required' : 'no API key needed' }}
              </span>
            </div>
          </div>

          <div v-if="!agentProviders.length" class="px-4 py-4 text-[11px] text-slate-500 flex flex-wrap items-center justify-between gap-2">
            <span>No cloud gateway is connected. The local model remains available for the coding agent.</span>
            <button v-if="!showAgentConnectForm" @click="showAgentConnectForm = true" class="text-emerald-700 hover:underline font-semibold">
              Connect a gateway
            </button>
          </div>
          <div v-else class="overflow-x-auto">
            <table class="np-table w-full">
              <thead>
                <tr>
                  <th>Gateway</th>
                  <th>Agent id</th>
                  <th>Endpoint</th>
                  <th>Models</th>
                  <th>Key</th>
                  <th class="text-right">Actions</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="entry in agentProviders" :key="`${entry.orphan ? 'config' : 'row'}-${entry.agent_provider_id || entry.provider_id}`">
                  <td class="font-semibold text-slate-800">
                    {{ entry.preset_label || entry.name }}
                    <span class="block text-[10px] font-normal text-slate-400">{{ entry.preset_id }}</span>
                    <span v-if="entry.orphan" class="block text-[9px] font-normal text-amber-600">Orphaned configuration</span>
                  </td>
                  <td class="font-mono text-[10px] text-slate-600">{{ entry.agent_provider_id }}</td>
                  <td class="font-mono text-[10px] text-slate-500 truncate max-w-[220px]" :title="entry.base_url">{{ entry.base_url || '—' }}</td>
                  <td class="text-[11px] text-slate-600">{{ (entry.models || []).length }}</td>
                  <td>
                    <span
                      class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                      :class="entry.has_key ? 'bg-emerald-100 text-emerald-700' : 'bg-amber-100 text-amber-700'"
                    >{{ entry.has_key ? 'Stored' : 'Missing' }}</span>
                  </td>
                  <td class="text-right">
                    <button @click="disconnectAgentProvider(entry)" class="text-slate-500 hover:text-rose-600" title="Disconnect">
                      <Trash2 class="w-3.5 h-3.5 inline" />
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- Direct CLI access -->
        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex items-center justify-between">
            <span class="flex items-center gap-2">
              <TerminalSquare class="w-3.5 h-3.5 text-violet-600" />
              <span>OpenCode CLI console</span>
              <span
                class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                :class="cliInfo.installed ? 'bg-emerald-100 text-emerald-700' : 'bg-slate-200 text-slate-500'"
              >{{ cliInfo.installed ? 'Installed' : 'Not installed' }}</span>
            </span>
            <div class="flex items-center gap-1.5">
              <button @click="loadAgentCli" :disabled="busy === 'agent'" class="np-btn-secondary" title="Refresh the CLI status">
                <RefreshCw class="w-3.5 h-3.5" />
                <span>Refresh</span>
              </button>
              <button @click="runCli('models')" :disabled="busy === 'cli' || !cliInfo.installed" class="np-btn-secondary">
                <Search class="w-3.5 h-3.5" />
                <span>List models</span>
              </button>
            </div>
          </div>

          <div class="p-4 space-y-4">
            <div class="grid grid-cols-2 xl:grid-cols-4 gap-2">
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Binary</div>
                <div class="text-[11px] font-semibold text-slate-800 font-mono truncate" :title="cliInfo.binary">{{ cliInfo.binary || '—' }}</div>
              </div>
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Version</div>
                <div class="text-[11px] font-semibold text-slate-800">{{ cliInfo.version || '—' }}</div>
              </div>
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Local model</div>
                <div class="text-[11px] font-semibold text-slate-800 truncate" :title="cliInfo.model">{{ cliInfo.model || 'Not configured' }}</div>
              </div>
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Service</div>
                <div class="text-[11px] font-semibold text-slate-800 font-mono truncate" :title="cliInfo.service_unit">{{ cliInfo.service_unit || '—' }}</div>
              </div>
            </div>

            <div class="rounded border border-slate-200 p-3 space-y-2">
              <div class="flex flex-wrap items-start justify-between gap-2">
                <div>
                  <label for="cli-work-path" class="block text-[11px] font-semibold text-slate-700">Work path</label>
                  <p class="text-[10px] text-slate-500 mt-0.5">
                    Choose the source folder of a deployment or hosted application.
                  </p>
                </div>
                <span
                  v-if="selectedWorkPath"
                  class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                  :class="!selectedWorkPath.exists
                    ? 'bg-slate-200 text-slate-600'
                    : selectedWorkPath.writable
                      ? 'bg-emerald-100 text-emerald-700'
                      : 'bg-amber-100 text-amber-700'"
                >{{ !selectedWorkPath.exists ? 'Missing' : selectedWorkPath.writable ? (selectedWorkPath.status || 'Ready') : 'Access on save' }}</span>
              </div>
              <select id="cli-work-path" v-model="cliForm.working_dir" class="np-input">
                <option value="" disabled>Select a source folder…</option>
                <option v-if="cliForm.working_dir && !selectedWorkPath" :value="cliForm.working_dir" disabled>
                  Unavailable: {{ cliForm.working_dir }}
                </option>
                <optgroup v-for="group in workPathGroups" :key="group.kind" :label="group.label">
                  <option
                    v-for="path in group.paths"
                    :key="path.path"
                    :value="path.path"
                    :disabled="!path.exists"
                  >{{ path.label }}{{ path.exists ? '' : ' (missing)' }}</option>
                </optgroup>
              </select>
              <p class="text-[10px] text-slate-400 truncate" :title="cliForm.working_dir">{{ cliForm.working_dir || 'No work path selected' }}</p>
              <p class="text-[10px] text-slate-400">
                Saving or running grants the coding agent access to the selected application source.
              </p>
            </div>

            <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <label class="block">
                <span class="text-[10px] font-semibold text-slate-600">Model</span>
                <select v-model="cliForm.model" class="np-input mt-1 font-mono text-[10px]">
                  <option value="">Default model</option>
                  <option v-for="m in cliModels" :key="m.id" :value="m.id">{{ m.id }}</option>
                </select>
              </label>
              <label class="block">
                <span class="text-[10px] font-semibold text-slate-600">Agent</span>
                <select v-model="cliForm.agent" class="np-input mt-1">
                  <option value="build">build (full coding agent)</option>
                  <option value="plan">plan (investigate only)</option>
                </select>
              </label>
            </div>

            <div class="flex flex-wrap items-end gap-2">
              <label class="block flex-1 min-w-[220px]">
                <span class="text-[10px] font-semibold text-slate-600">Session</span>
                <input
                  v-model="cliForm.session_id"
                  class="np-input mt-1 font-mono text-[10px]"
                  placeholder="Generated by the server after the first run"
                  readonly
                />
                <p class="text-[10px] text-slate-400 mt-1">
                  The server creates the first session id. The same session keeps the context between two runs.
                </p>
              </label>
              <button @click="newCliSession" class="np-btn-secondary" title="Start a new session">
                <Plus class="w-3.5 h-3.5" />
                <span>New session</span>
              </button>
            </div>

            <div>
              <div class="flex items-center justify-between mb-1">
                <label class="block text-[11px] font-semibold text-slate-700">Prompt</label>
                <span class="text-[10px] text-slate-400">
                  Attach a file, image, PDF or JPEG below
                </span>
              </div>
              <textarea
                v-model="cliForm.prompt"
                rows="4"
                @paste="onCliPaste"
                placeholder="e.g. Fix the failing health check in the deployment and explain the change."
                class="np-input resize-y leading-relaxed font-mono text-[11px]"
              ></textarea>
              <!-- Attached files -->
              <div v-if="cliAttachments.length" class="flex flex-wrap gap-1.5 mt-2">
                <span
                  v-for="att in cliAttachments"
                  :key="att.id"
                  class="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-slate-50 px-2 py-1 text-[10px] text-slate-700"
                >
                  <Image v-if="att.kind === 'image'" class="w-3 h-3" />
                  <FileText v-else class="w-3 h-3" />
                  <span class="max-w-[180px] truncate font-medium">{{ att.name }}</span>
                  <span class="text-slate-400">{{ att.size_text }}</span>
                  <button type="button" class="text-slate-400 hover:text-rose-600" title="Remove" @click="removeCliAttachment(att)">
                    <X class="w-3 h-3" />
                  </button>
                </span>
              </div>
              <div class="flex items-center gap-2 mt-2">
                <input
                  ref="cliFileInput"
                  type="file"
                  multiple
                  class="hidden"
                  :accept="attachmentAccept"
                  @change="onCliFiles"
                />
                <button
                  type="button"
                  class="np-btn-secondary"
                  :disabled="busy === 'cli' || uploadingCli || cliAttachments.length >= maxAttachments"
                  title="Attach an image, a PDF or a text file"
                  @click="cliFileInput?.click()"
                >
                  <Loader2 v-if="uploadingCli" class="w-3.5 h-3.5 animate-spin" />
                  <Paperclip v-else class="w-3.5 h-3.5" />
                  <span>Attach file</span>
                </button>
                <span class="text-[10px] text-slate-400">
                  Images, PDF and JPEG are passed to the CLI with --file.
                </span>
              </div>
            </div>

            <div class="flex flex-wrap items-center gap-2">
              <button
                @click="runCli('run')"
                :disabled="busy === 'cli' || uploadingCli || !cliInfo.installed || (!cliForm.prompt.trim() && !cliAttachments.length) || !selectedWorkPath || !selectedWorkPath.exists"
                class="np-btn-primary"
              >
                <Loader2 v-if="busy === 'cli'" class="w-3.5 h-3.5 animate-spin" />
                <Send v-else class="w-3.5 h-3.5" />
                <span>Run task</span>
              </button>
              <button
                @click="saveAgentDefaults"
                :disabled="busy === 'agent' || !selectedWorkPath || !selectedWorkPath.exists"
                class="np-btn-secondary"
                title="Use this source folder and model as the defaults for agent chats"
              >
                <Check class="w-3.5 h-3.5" />
                <span>Save for agent sessions</span>
              </button>
              <span class="text-[10px] text-slate-500">
                The selected source becomes the default work path for agent sessions. Every run is audited.
              </span>
            </div>

            <div v-if="cliOutput" class="rounded border border-slate-800 bg-slate-900 p-3">
              <div class="flex items-center justify-between mb-1.5">
                <span class="text-[10px] font-bold uppercase tracking-wide text-slate-400">Console</span>
                <span class="text-[10px] font-mono text-slate-400">
                  exit {{ cliResult.returncode }} · {{ cliResult.elapsed_seconds }}s
                  <template v-if="cliResult.session_id"> · {{ cliResult.session_id }}</template>
                </span>
              </div>
              <pre class="text-[11px] font-mono text-slate-100 whitespace-pre-wrap break-words max-h-96 overflow-y-auto">{{ cliOutput }}</pre>
            </div>

            <!-- The service behind the agentic mode and the web interface -->
            <div class="rounded border border-slate-200 bg-slate-50/60 p-3 space-y-2">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="text-[11px] font-semibold text-slate-700">
                  The agent service
                  <span
                    class="ml-1 px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                    :class="cliInfo.service_running ? 'bg-emerald-100 text-emerald-700' : 'bg-amber-100 text-amber-700'"
                  >{{ cliInfo.service_running ? 'Running' : (cliInfo.autostart ? 'Stopped · on demand' : 'Stopped') }}</span>
                </div>
                <div class="flex items-center gap-1.5">
                  <button
                    v-if="cliInfo.installed"
                    @click="controlAgent(cliInfo.service_running ? 'stop' : 'start')"
                    :disabled="busy === 'agent'"
                    class="np-btn-secondary"
                  >
                    <Power class="w-3.5 h-3.5" />
                    <span>{{ cliInfo.service_running ? 'Stop' : 'Start' }}</span>
                  </button>
                  <button @click="switchSection('chat')" class="np-btn-secondary" title="Talk to the agent in the chat">
                    <MessageSquare class="w-3.5 h-3.5" />
                    <span>Talk to the agent</span>
                  </button>
                </div>
              </div>
              <p class="text-[10px] text-slate-500">
                The service owns the sessions of the agentic chat and serves the web interface of
                OpenCode on <span class="font-mono">{{ cliInfo.web_url || '—' }}</span>.
                <template v-if="cliInfo.loopback_only">
                  It only listens on the loopback interface, so the browser of the panel reaches it
                  through the panel itself.
                </template>
                <template v-else>
                  It listens on a public interface - protect it with a firewall rule and a
                  certificate.
                </template>
              </p>
            </div>
          </div>
        </div>
      </div>

      <!-- ============================ SETTINGS ============================ -->
      <div v-else-if="activeSection === 'settings'" class="flex-1 overflow-y-auto p-5 space-y-4">
        <!-- Agentic engine (OpenCode CLI) -->
        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex items-center justify-between">
            <span class="flex items-center gap-2">
              <TerminalSquare class="w-3.5 h-3.5 text-violet-600" />
              <span>Agentic Engine (OpenCode CLI)</span>
              <span
                class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                :class="agentStatus.running ? 'bg-emerald-100 text-emerald-700' : agentStatus.installed ? 'bg-amber-100 text-amber-700' : 'bg-slate-200 text-slate-500'"
              >{{ agentStatus.running ? 'Running' : agentStatus.installed ? (agentStatus.on_demand ? 'Stopped · on demand' : 'Stopped') : 'Not installed' }}</span>
            </span>
            <div class="flex items-center gap-1.5">
              <button @click="loadAgent" :disabled="busy === 'agent'" class="np-btn-secondary" title="Refresh the agent status">
                <RefreshCw class="w-3.5 h-3.5" />
                <span>Refresh</span>
              </button>
              <button @click="runAgentSelfTest" :disabled="busy === 'agent'" class="np-btn-secondary" title="Run a tiny agentic task">
                <Activity class="w-3.5 h-3.5" />
                <span>Self-test</span>
              </button>
              <button
                v-if="agentStatus.installed"
                @click="controlAgent(agentStatus.running ? 'stop' : 'start')"
                :disabled="busy === 'agent'"
                class="np-btn-secondary"
              >
                <Power class="w-3.5 h-3.5" />
                <span>{{ agentStatus.running ? 'Stop' : 'Start' }}</span>
              </button>
              <button
                v-if="agentStatus.installed"
                @click="controlAgent('restart')"
                :disabled="busy === 'agent'"
                class="np-btn-secondary"
              >
                <RefreshCw class="w-3.5 h-3.5" />
                <span>Restart</span>
              </button>
              <button @click="switchSection('cli')" class="np-btn-secondary" title="Open the OpenCode CLI">
                <TerminalSquare class="w-3.5 h-3.5" />
                <span>Open the CLI</span>
              </button>
            </div>
          </div>

          <div class="p-4 space-y-3">
            <div class="rounded border border-violet-200 bg-violet-50/60 px-3 py-2 text-[10px] text-violet-800">
              <span class="font-semibold">The agent runs on demand.</span>
              It is stopped while nothing needs it, a request that needs the agent
              (a chat in Full Agentic Mode, the self-test) starts the service and it is
              stopped again after
              <span class="font-semibold">{{ Math.round((agentStatus.idle_stop_seconds || 0) / 60) || 15 }}</span>
              minutes without a request.
            </div>

            <label class="flex items-start gap-2 cursor-pointer">
              <input v-model="settingsForm.agentic_mode" type="checkbox" class="rounded mt-0.5" @change="onAgenticModeChanged" />
              <span>
                <span class="text-[11px] font-semibold text-slate-800">Full Agentic Mode</span>
                <span class="block text-[10px] text-slate-500">
                  Hand every request to the OpenCode CLI agent running on this server. It works directly with the
                  source code of the hosted applications, reads and writes files, runs commands, searches the file
                  system and fixes security issues. The model is the one of the agent settings; a gateway that is
                  added with an API key becomes the model of the agent automatically.
                </span>
              </span>
            </label>

            <div class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-2">
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Version</div>
                <div class="text-[11px] font-semibold text-slate-800">{{ agentStatus.version || '—' }}</div>
              </div>
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Model</div>
                <div class="text-[11px] font-semibold text-slate-800 truncate" :title="agentStatus.model">{{ agentStatus.model || '—' }}</div>
              </div>
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Endpoint</div>
                <div class="text-[11px] font-semibold text-slate-800 font-mono truncate" :title="agentStatus.base_url">{{ agentStatus.base_url || '—' }}</div>
              </div>
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Agents</div>
                <div class="text-[11px] font-semibold text-slate-800">{{ (agentStatus.agents || []).length }} built-in</div>
              </div>
            </div>

            <div class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-2">
              <label class="block">
                <span class="text-[10px] font-semibold text-slate-600">Default work path</span>
                <select v-model="agentForm.working_dir" class="np-input mt-1 font-mono text-[10px]">
                  <option
                    v-if="agentForm.working_dir && !cliWorkspaces.some((path) => path.path === agentForm.working_dir)"
                    :value="agentForm.working_dir"
                  >Current path · {{ agentForm.working_dir }}</option>
                  <optgroup v-for="group in workPathGroups" :key="group.kind" :label="group.label">
                    <option
                      v-for="path in group.paths"
                      :key="path.path"
                      :value="path.path"
                      :disabled="!path.exists"
                    >{{ path.label }}{{ path.exists ? '' : ' (missing)' }}</option>
                  </optgroup>
                </select>
              </label>
              <label class="block">
                <span class="text-[10px] font-semibold text-slate-600">Agent</span>
                <select v-model="agentForm.agent" class="np-input mt-1">
                  <option value="build">build (full coding agent)</option>
                  <option value="plan">plan (investigate only)</option>
                </select>
              </label>
              <label class="block">
                <span class="text-[10px] font-semibold text-slate-600">Model</span>
                <select v-model="agentForm.model" class="np-input mt-1 font-mono text-[10px]">
                  <option value="">Automatic</option>
                  <option
                    v-for="choice in agentModelChoices"
                    :key="choice.reference"
                    :value="choice.reference"
                  >{{ choice.provider_name }} · {{ choice.model }}</option>
                </select>
                <span class="block text-[10px] text-slate-400 mt-0.5">
                  The model of the coding agent. A cloud gateway uses the model it offers.
                </span>
              </label>
              <label class="block">
                <span class="text-[10px] font-semibold text-slate-600">Timeout (seconds)</span>
                <input v-model.number="agentForm.timeout" type="number" min="60" max="3600" class="np-input mt-1" />
              </label>
            </div>

            <div class="flex items-center gap-2">
              <button @click="saveAgent" :disabled="busy === 'agent'" class="np-btn-primary">
                <Check class="w-3.5 h-3.5" />
                <span>Save agent settings</span>
              </button>
              <span class="text-[10px] text-slate-500 truncate">{{ agentStatus.detail }}</span>
            </div>
          </div>
        </div>

        <!-- Local LLM engine -->
        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex items-center justify-between">
            <span class="flex items-center gap-2">
              <Cpu class="w-3.5 h-3.5 text-emerald-600" />
              <span>Local LLM Engine (llama.cpp)</span>
              <span
                class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                :class="engineStatus.running ? 'bg-emerald-100 text-emerald-700' : engineStatus.installed ? 'bg-amber-100 text-amber-700' : 'bg-slate-200 text-slate-500'"
              >{{ engineStatus.running ? 'Running' : engineStatus.installed ? 'Stopped' : 'Not installed' }}</span>
            </span>
            <div class="flex items-center gap-1.5">
              <button @click="loadEngine" :disabled="busy === 'engine'" class="np-btn-secondary" title="Refresh the engine status">
                <RefreshCw class="w-3.5 h-3.5" />
                <span>Refresh</span>
              </button>
              <button @click="runEngineSelfTest" :disabled="busy === 'engine'" class="np-btn-secondary" title="Send a probe prompt through the local model">
                <Activity class="w-3.5 h-3.5" />
                <span>Self-test</span>
              </button>
              <button
                v-if="engineStatus.installed"
                @click="controlEngine(engineStatus.running ? 'stop' : 'start')"
                :disabled="busy === 'engine'"
                class="np-btn-secondary"
              >
                <Power class="w-3.5 h-3.5" />
                <span>{{ engineStatus.running ? 'Stop' : 'Start' }}</span>
              </button>
              <button
                v-if="engineStatus.installed"
                @click="controlEngine('restart')"
                :disabled="busy === 'engine'"
                class="np-btn-secondary"
              >
                <RefreshCw class="w-3.5 h-3.5" />
                <span>Restart</span>
              </button>
            </div>
          </div>

          <div class="p-4 space-y-3">
            <label class="flex items-start gap-2 cursor-pointer">
              <input v-model="settingsForm.lightweight_mode" type="checkbox" class="rounded mt-0.5" @change="onLightweightModeChanged" />
              <span>
                <span class="text-[11px] font-semibold text-slate-800">Lightweight AI Mode</span>
                <span class="block text-[10px] text-slate-500">
                  Answer every request with the local model that runs inside this server. It is fast, private and
                  needs no API key. Turn it off to use the cloud provider selected in the chat header. The mode
                  cannot run together with Full Agentic Mode: the agent answers the request instead.
                </span>
              </span>
            </label>

            <div class="grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-6 gap-2">
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Model</div>
                <div class="text-[11px] font-semibold text-slate-800 truncate" :title="engineStatus.model_path">{{ engineStatus.alias || '—' }}</div>
              </div>
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Quantisation</div>
                <div class="text-[11px] font-semibold text-slate-800">{{ engineStatus.quantization || '—' }}</div>
              </div>
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Context</div>
                <div class="text-[11px] font-semibold text-slate-800">{{ engineStatus.context_size ? formatNumber(engineStatus.context_size) + ' tok' : '—' }}</div>
              </div>
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Threads</div>
                <div class="text-[11px] font-semibold text-slate-800">{{ engineStatus.threads || '—' }}</div>
              </div>
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Tool calls</div>
                <div class="text-[11px] font-semibold" :class="engineStatus.supports_tools ? 'text-emerald-600' : 'text-slate-500'">
                  {{ engineStatus.supports_tools ? 'Supported' : 'No' }}
                </div>
              </div>
              <div class="rounded border border-slate-200 bg-slate-50/60 p-2.5">
                <div class="text-[9px] font-bold uppercase tracking-wide text-slate-400">Endpoint</div>
                <div class="text-[11px] font-semibold text-slate-800 font-mono truncate" :title="engineStatus.base_url">{{ engineStatus.base_url || '—' }}</div>
              </div>
            </div>

            <div class="text-[10px] text-slate-500 flex items-center gap-2">
              <span class="font-semibold text-slate-600">Service:</span>
              <span class="font-mono">{{ engineStatus.service_unit }}</span>
              <span class="truncate">{{ engineStatus.detail }}</span>
            </div>
          </div>
        </div>

        <!-- Providers -->
        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex items-center justify-between">
            <span>Model Providers</span>
            <button @click="openProviderModal()" class="np-btn-primary">
              <Plus class="w-3.5 h-3.5" />
              <span>Add Provider</span>
            </button>
          </div>
          <div v-if="!providers.length" class="p-6 text-center text-[11px] text-slate-500">
            No provider configured yet. Add one with its API key to enable the assistant.
          </div>
          <table v-else class="np-table w-full">
            <thead>
              <tr>
                <th>Name</th>
                <th>Type</th>
                <th>API Key</th>
                <th>Default model</th>
                <th>Status</th>
                <th class="text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="p in providers" :key="p.id">
                <td class="font-semibold text-slate-800">
                  {{ p.name }}
                  <span v-if="p.is_default" class="ml-1 px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-700 text-[9px] font-bold">DEFAULT</span>
                </td>
                <td class="uppercase text-[10px] text-slate-600">{{ p.kind }}</td>
                <td class="font-mono text-[10px] text-slate-500">
                  {{ p.has_api_key ? p.api_key_hint : '—' }}
                </td>
                <td class="text-[11px] text-slate-600">{{ p.default_model || '—' }}</td>
                <td>
                  <span
                    class="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase"
                    :class="p.is_enabled ? 'bg-emerald-100 text-emerald-700' : 'bg-slate-200 text-slate-500'"
                  >{{ p.is_enabled ? 'Enabled' : 'Disabled' }}</span>
                </td>
                <td class="text-right whitespace-nowrap">
                  <button @click="openProviderModal(p)" class="text-slate-500 hover:text-emerald-600" title="Edit">
                    <Settings2 class="w-3.5 h-3.5 inline" />
                  </button>
                  <button @click="testProvider(p)" class="text-slate-500 hover:text-emerald-600 ml-2" title="Test connection">
                    <Plug class="w-3.5 h-3.5 inline" />
                  </button>
                  <button @click="deleteProvider(p)" class="text-slate-500 hover:text-rose-600 ml-2" title="Delete">
                    <Trash2 class="w-3.5 h-3.5 inline" />
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- Assistant configuration -->
        <div class="np-card overflow-hidden">
          <div class="px-4 py-2.5 border-b border-slate-200 font-semibold text-xs flex items-center justify-between">
            <span>Assistant Configuration</span>
            <button @click="saveSettings" :disabled="busy === 'settings'" class="np-btn-primary">
              <Check class="w-3.5 h-3.5" />
              <span>Save</span>
            </button>
          </div>
          <div class="p-4 space-y-4">
            <div>
              <label class="block text-[11px] font-semibold text-slate-700 mb-1">System prompt</label>
              <textarea
                v-model="settingsForm.system_prompt"
                rows="5"
                placeholder="Leave empty to use the built-in terminal-agent instructions."
                class="np-input resize-y leading-relaxed font-mono text-[11px]"
              ></textarea>
              <p class="text-[10px] text-slate-400 mt-1">
                The assistant behaves like a terminal agent: it gathers real facts through the ChatOps tools before answering.
              </p>
            </div>

            <div class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-3">
              <div>
                <label class="block text-[11px] font-semibold text-slate-700 mb-1">Default provider</label>
                <select v-model.number="settingsForm.default_provider_id" class="np-input">
                  <option :value="null">Auto</option>
                  <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }}</option>
                </select>
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-700 mb-1">Default model</label>
                <input v-model="settingsForm.default_model" class="np-input" placeholder="e.g. claude-sonnet-4-5" />
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-700 mb-1">Temperature ({{ settingsForm.temperature }})</label>
                <input v-model.number="settingsForm.temperature" type="range" min="0" max="2" step="0.1" class="w-full" />
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-700 mb-1">Max tool iterations</label>
                <input v-model.number="settingsForm.max_iterations" type="number" min="1" max="24" class="np-input" />
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-700 mb-1">History limit</label>
                <input v-model.number="settingsForm.history_limit" type="number" min="1" max="200" class="np-input" />
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-700 mb-1">Quota window (days)</label>
                <input v-model.number="settingsForm.quota_window_days" type="number" min="1" max="365" class="np-input" />
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-700 mb-1">Request quota (0 = unlimited)</label>
                <input v-model.number="settingsForm.quota_requests" type="number" min="0" class="np-input" />
              </div>
              <div>
                <label class="block text-[11px] font-semibold text-slate-700 mb-1">Input token quota</label>
                <input v-model.number="settingsForm.quota_input_tokens" type="number" min="0" class="np-input" />
              </div>
            </div>

            <div class="space-y-2">
              <label class="flex items-center gap-2 cursor-pointer">
                <input v-model="settingsForm.chatops_enabled" type="checkbox" class="rounded" />
                <span class="text-[11px] text-slate-700">Enable ChatOps tools</span>
              </label>
              <p class="text-[10px] text-slate-500">
                While this is off, the chat answers with text only: the agent receives no tools at all.
              </p>
              <label class="flex items-center gap-2 cursor-pointer">
                <input v-model="settingsForm.destructive_allowed" type="checkbox" class="rounded" :disabled="!settingsForm.chatops_enabled" />
                <span class="text-[11px] text-slate-700" :class="!settingsForm.chatops_enabled ? 'text-slate-400' : ''">
                  Allow destructive actions
                  <span class="text-slate-400">(service control, container actions, shell commands)</span>
                </span>
              </label>
              <p class="text-[10px] text-slate-500">
                The read-only tools (status, logs, list) work as soon as ChatOps is enabled. The destructive ones
                stay blocked until this switch is on. Every action of the assistant is written to the audit log.
              </p>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- ===================== Provider Modal ===================== -->
    <div v-if="showProviderModal" class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
      <div class="bg-white rounded-lg shadow-xl w-full max-w-md overflow-hidden">
        <div class="px-4 py-2.5 border-b border-slate-200 flex items-center justify-between">
          <span class="text-xs font-bold text-slate-900">{{ editingProviderId ? 'Edit Provider' : 'Add Provider' }}</span>
          <button @click="showProviderModal = false" class="text-slate-400 hover:text-slate-700">
            <X class="w-4 h-4" />
          </button>
        </div>
        <div class="p-4 space-y-3">
          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">Name</label>
            <input v-model="providerForm.name" class="np-input" placeholder="e.g. Anthropic Main" />
          </div>
          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">Gateway preset</label>
            <select v-model="providerForm.preset_id" class="np-input" @change="applyProviderPreset">
              <option value="">No preset (custom endpoint)</option>
              <option v-for="preset in providerPresets" :key="preset.id" :value="preset.id">
                {{ preset.label }}
              </option>
            </select>
            <p class="text-[10px] text-slate-400 mt-1">
              The preset fills the endpoint and the model list. The API key is always the one you paste.
            </p>
            <p class="text-[10px] text-slate-400 mt-1">
              A gateway with an API key is connected to the OpenCode agent right away: the agent uses its model and
              works with the source code of the hosted applications.
            </p>
            <p class="text-[10px] text-slate-400 mt-1">
              The model of the agent is chosen automatically. The panel compares the model with the catalogue of
              the gateway and uses a model the gateway still offers when the selected one reached its end of life.
            </p>
          </div>
          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">Provider type</label>
            <select v-model="providerForm.kind" class="np-input">
              <option value="local">Local (llama.cpp on this server)</option>
              <option value="opencode">OpenCode agent (on this server)</option>
              <option value="anthropic">Anthropic (Claude)</option>
              <option value="openai">OpenAI compatible</option>
              <option value="ollama">Ollama (local)</option>
              <option value="custom">Custom endpoint</option>
            </select>
            <p v-if="providerForm.kind === 'local'" class="text-[10px] text-slate-400 mt-1">
              The built-in engine on this server. It needs no API key - the shared secret is read from
              <span class="font-mono">/etc/nexopanel/llm.env</span>.
            </p>
            <p v-else-if="providerForm.kind === 'opencode'" class="text-[10px] text-slate-400 mt-1">
              The OpenCode CLI agent running on this server. It needs no API key - the password is read from
              <span class="font-mono">/etc/nexopanel/agent.env</span>.
            </p>
          </div>
          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">API key</label>
            <div class="relative">
              <input
                v-model="providerForm.api_key"
                :type="showApiKey ? 'text' : 'password'"
                class="np-input pr-8"
                :placeholder="editingProviderId ? 'Leave empty to keep the current key' : 'Paste the provider API key'"
                autocomplete="off"
              />
              <button
                type="button"
                @click="showApiKey = !showApiKey"
                class="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600"
              >
                <EyeOff v-if="showApiKey" class="w-3.5 h-3.5" />
                <Eye v-else class="w-3.5 h-3.5" />
              </button>
            </div>
            <p class="text-[10px] text-slate-400 mt-1">The key is encrypted with the panel master key and is never shown again.</p>
          </div>
          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">Base URL</label>
            <input v-model="providerForm.base_url" class="np-input" placeholder="https://api.anthropic.com" />
          </div>
          <div>
            <label class="block text-[11px] font-semibold text-slate-700 mb-1">Default model</label>
            <input v-model="providerForm.default_model" class="np-input" placeholder="claude-sonnet-4-5" />
          </div>
          <div class="flex items-center gap-4 pt-1">
            <label class="flex items-center gap-1.5 cursor-pointer">
              <input v-model="providerForm.is_enabled" type="checkbox" class="rounded" />
              <span class="text-[11px] text-slate-700">Enabled</span>
            </label>
            <label class="flex items-center gap-1.5 cursor-pointer">
              <input v-model="providerForm.is_default" type="checkbox" class="rounded" />
              <span class="text-[11px] text-slate-700">Default provider</span>
            </label>
          </div>
        </div>
        <div class="px-4 py-3 border-t border-slate-200 flex items-center justify-end gap-2 bg-slate-50">
          <button @click="showProviderModal = false" class="np-btn-secondary">Cancel</button>
          <button @click="saveProvider" :disabled="busy === 'provider'" class="np-btn-primary">
            <Check class="w-3.5 h-3.5" />
            <span>{{ editingProviderId ? 'Save changes' : 'Add provider' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- ===================== Import Skill Pack Modal ===================== -->
    <div v-if="showImportModal" class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
      <div class="bg-white rounded-lg shadow-xl w-full max-w-2xl overflow-hidden flex flex-col max-h-[80vh]">
        <div class="px-4 py-2.5 border-b border-slate-200 flex items-center justify-between">
          <span class="text-xs font-bold text-slate-900">Import Skill Pack</span>
          <button @click="showImportModal = false" class="text-slate-400 hover:text-slate-700">
            <X class="w-4 h-4" />
          </button>
        </div>
        <div class="p-4 space-y-3 overflow-y-auto">
          <div v-for="pack in catalog" :key="pack.slug" class="rounded-lg border border-slate-200 p-3.5 space-y-2">
            <div class="flex items-start justify-between gap-2">
              <div class="flex items-center gap-2">
                <Package class="w-3.5 h-3.5 text-emerald-600" />
                <span class="text-[12px] font-bold text-slate-900">{{ pack.name }}</span>
              </div>
              <button
                @click="importSkill(pack.slug)"
                :disabled="pack.installed || busy === 'import'"
                class="np-btn-secondary"
              >
                <Check v-if="pack.installed" class="w-3.5 h-3.5" />
                <Download v-else class="w-3.5 h-3.5" />
                <span>{{ pack.installed ? 'Installed' : 'Import' }}</span>
              </button>
            </div>
            <p class="text-[11px] text-slate-600 leading-relaxed">{{ pack.description }}</p>
            <div>
              <div class="text-[10px] font-semibold uppercase tracking-wide text-slate-400 mb-1">Trigger keywords</div>
              <div class="flex flex-wrap gap-1">
                <span
                  v-for="kw in pack.trigger_keywords"
                  :key="kw"
                  class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 text-[10px] font-medium"
                >{{ kw }}</span>
              </div>
            </div>
          </div>
          <div v-if="!catalog.length" class="py-6 text-center text-[11px] text-slate-500">
            No skill packs available in the catalog.
          </div>
        </div>
        <div class="px-4 py-3 border-t border-slate-200 flex items-center justify-end bg-slate-50">
          <button @click="showImportModal = false" class="np-btn-secondary">Close</button>
        </div>
      </div>
    </div>

    <!-- ===================== Upgrade Modal ===================== -->
    <div v-if="showUpgradeModal" class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
      <div class="bg-white rounded-lg shadow-xl w-full max-w-sm overflow-hidden">
        <div class="px-4 py-4 text-center border-b border-slate-200">
          <div class="w-10 h-10 rounded-xl bg-slate-800 text-white flex items-center justify-center mx-auto mb-2">
            <Crown class="w-5 h-5" />
          </div>
          <div class="text-sm font-bold text-slate-900">Upgrade to PRO</div>
          <p class="text-[11px] text-slate-500 mt-1">
            You are on the FREE tier of the AI module (v{{ moduleVersion }}). PRO unlocks higher quotas and
            additional model providers.
          </p>
        </div>
        <ul class="px-4 py-3 space-y-1.5 text-[11px] text-slate-600">
          <li class="flex items-center gap-2"><Check class="w-3.5 h-3.5 text-emerald-600" /> Higher token and request quotas</li>
          <li class="flex items-center gap-2"><Check class="w-3.5 h-3.5 text-emerald-600" /> More model providers and models</li>
          <li class="flex items-center gap-2"><Check class="w-3.5 h-3.5 text-emerald-600" /> Extended ChatOps capabilities</li>
        </ul>
        <div class="px-4 py-3 border-t border-slate-200 flex items-center justify-end gap-2 bg-slate-50">
          <button @click="showUpgradeModal = false" class="np-btn-secondary">Not now</button>
          <button @click="showUpgradeModal = false" class="np-btn-primary">
            <Crown class="w-3.5 h-3.5" />
            <span>Upgrade now</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import {
  Activity,
  ArrowUp,
  BookOpen,
  BrainCircuit,
  Check,
  Cpu,
  Crown,
  Download,
  Eye,
  EyeOff,
  FileText,
  Gauge,
  Image,
  Loader2,
  MessageSquare,
  Package,
  Paperclip,
  Plug,
  Plus,
  Power,
  RefreshCw,
  Search,
  Send,
  Settings2,
  Sparkles,
  TerminalSquare,
  Trash2,
  X,
  Zap,
} from 'lucide-vue-next'

type Section = 'chat' | 'skills' | 'quota' | 'models' | 'chatops' | 'cli' | 'settings'

const { apiFetch } = useApi()

const moduleVersion = ref('8.0.8')
const activeSection = ref<Section>('chat')
const busy = ref('')
const error = ref('')

const overview = ref<any>(null)
const providers = ref<any[]>([])
const conversations = ref<any[]>([])
const currentConversationId = ref<number | null>(null)
const messages = ref<any[]>([])
const chatInput = ref('')
const sending = ref(false)
const selectedProviderId = ref<number | null>(null)

// Files attached to a prompt. The upload happens before the message is sent;
// only the id of the stored attachment travels with the chat request.
const maxAttachments = 8
const attachmentAccept = [
  'image/*',
  '.pdf',
  '.txt', '.md', '.markdown', '.rst', '.csv', '.tsv', '.log',
  '.json', '.jsonl', '.yaml', '.yml', '.xml', '.html', '.htm',
  '.css', '.scss', '.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx', '.vue',
  '.py', '.php', '.rb', '.go', '.rs', '.java', '.kt', '.c', '.h', '.cpp',
  '.hpp', '.cs', '.sh', '.bash', '.zsh', '.sql', '.ini', '.conf', '.cfg',
  '.env', '.toml', '.properties', '.service', '.nginx',
].join(',')
const chatAttachments = ref<any[]>([])
const cliAttachments = ref<any[]>([])
const uploadingChat = ref(false)
const uploadingCli = ref(false)
const chatFileInput = ref<HTMLInputElement | null>(null)
const cliFileInput = ref<HTMLInputElement | null>(null)
const selectedModel = ref('')
const chatType = ref<'general' | 'website'>('general')

const skillsPayload = ref<any>({ installed: [], catalog: [] })
const quota = ref<any>({ usage: {}, limits: {}, percent: {} })
const models = ref<any[]>([])
const chatops = ref<any>({ tools: [] })
const engineStatus = ref<any>({
  running: false,
  installed: false,
  enabled: true,
  base_url: '',
  alias: '',
  model_path: '',
  context_size: 0,
  threads: 0,
  detail: '',
  models: [],
  supports_tools: false,
  service_unit: 'nexopanel-llm.service',
})

// The local model manager.
const localModels = ref<any[]>([])
const localModelEngine = ref<any>({ alias: '', base_url: '', context_size: 0, threads: 0 })
const hfQuery = ref('')
const hfResults = ref<any[]>([])
const hfRepo = ref('')
const hfFiles = ref<any[]>([])
const downloadJobs = ref<any[]>([])
const showDownloadPanel = ref(false)
let downloadTimer: any = null

// The OpenCode agent (full agentic mode).
const agentStatus = ref<any>({
  installed: false,
  running: false,
  version: '',
  base_url: '',
  service_unit: 'nexopanel-opencode.service',
  working_dir: '/var/lib/nexopanel/workspace',
  model: '',
  models: [],
  agents: [],
  skills: [],
  detail: '',
})
const agentForm = reactive({
  working_dir: '/var/lib/nexopanel/workspace',
  agent: 'build',
  timeout: 900,
  model: '',
})

// The OpenCode CLI section: the provider connectivity and the direct CLI.
const providerPresets = ref<any[]>([])
const agentProviders = ref<any[]>([])
const showAgentConnectForm = ref(false)
const connectForm = reactive({
  preset_id: '',
  provider_id: null as number | null,
  api_key: '',
  base_url: '',
  models: '',
})
const cliInfo = ref<any>({
  installed: false,
  binary: '',
  version: '',
  config_file: '',
  env_file: '',
  service_unit: 'nexopanel-opencode.service',
  model: '',
  commands: [] as string[],
  providers: [] as any[],
  workspaces: [] as any[],
  models: [] as any[],
})
const cliWorkspaces = ref<any[]>([])
const cliModels = ref<any[]>([])
const agentDefaultsLoaded = ref(false)
const savedAgentWorkPath = ref('')
const cliOutput = ref('')
const cliResult = ref<any>({ returncode: 0, elapsed_seconds: 0, session_id: '' })
const cliForm = reactive({
  working_dir: '',
  model: '',
  agent: 'build',
  prompt: '',
  session_id: '',
})

const settingsForm = reactive({
  system_prompt: '',
  default_provider_id: null as number | null,
  default_model: '',
  temperature: 0.2,
  max_iterations: 8,
  history_limit: 40,
  chatops_enabled: true,
  destructive_allowed: false,
  lightweight_mode: true,
  agentic_mode: false,
  quota_input_tokens: 0,
  quota_output_tokens: 0,
  quota_requests: 0,
  quota_window_days: 30,
})

const showProviderModal = ref(false)
const editingProviderId = ref<number | null>(null)
const showApiKey = ref(false)
const providerForm = reactive({
  name: '',
  kind: 'anthropic',
  preset_id: '',
  api_key: '',
  base_url: '',
  default_model: '',
  models: [] as string[],
  is_enabled: true,
  is_default: false,
})

const showImportModal = ref(false)
const showUpgradeModal = ref(false)

const navSections = [
  { key: 'chat' as Section, label: 'Chat', icon: MessageSquare },
  { key: 'skills' as Section, label: 'Skills', icon: BookOpen },
  { key: 'quota' as Section, label: 'Quota', icon: Gauge },
  { key: 'models' as Section, label: 'Models', icon: Zap },
  { key: 'chatops' as Section, label: 'ChatOps', icon: TerminalSquare },
  { key: 'cli' as Section, label: 'OpenCode CLI', icon: TerminalSquare },
  { key: 'settings' as Section, label: 'Settings', icon: Settings2 },
]

const sectionTitle = computed(() => {
  const found = navSections.find((s) => s.key === activeSection.value)
  return found ? found.label : 'AI'
})

const sectionSubtitle = computed(() => {
  switch (activeSection.value) {
    case 'chat':
      return 'Talk to the AI Assistant about this server.'
    case 'skills':
      return 'Import skill packs that teach the assistant how to handle specific tasks.'
    case 'quota':
      return 'Token and request consumption for the current quota window.'
    case 'models':
      return 'The models exposed by each configured provider.'
    case 'chatops':
      return 'The operational tools the assistant can run on this server.'
    case 'cli':
      return 'Run the coding agent against an application source folder.'
    case 'settings':
      return 'Model providers and assistant configuration.'
    default:
      return ''
  }
})

const installedSkills = computed(() => skillsPayload.value.installed || [])
const catalog = computed(() => skillsPayload.value.catalog || [])
const suggestedPrompts = computed(() => overview.value?.suggested_prompts || [])
const disclaimer = computed(
  () =>
    overview.value?.disclaimer ||
    'Content generated by AI is for reference only. You are solely responsible for any judgments and actions based on it.'
)
const activeProviderName = computed(() => {
  const selected = providers.value.find((p) => p.id === selectedProviderId.value)
  if (selected) return selected.name
  const fallback = providers.value.find((p) => p.is_default) || providers.value[0]
  return fallback ? fallback.name : 'Not configured'
})
const availableModels = computed(() => {
  const selected = providers.value.find((p) => p.id === selectedProviderId.value)
  if (selected) return selected.models || []
  const fallback = providers.value.find((p) => p.is_default) || providers.value[0]
  return fallback ? fallback.models || [] : []
})

const connectPreset = computed(
  () => providerPresets.value.find((preset) => preset.id === connectForm.preset_id) || null
)

const workPathGroups = computed(() => {
  const labels: Record<string, string> = {
    workspace: 'General',
    deployment: 'Deployment sources',
    application: 'Application sources',
  }
  const order = ['workspace', 'deployment', 'application']
  const grouped = new Map<string, any[]>()
  for (const path of cliWorkspaces.value) {
    const kind = path.kind || 'workspace'
    if (!grouped.has(kind)) grouped.set(kind, [])
    grouped.get(kind)!.push(path)
  }
  return Array.from(grouped.entries())
    .sort(([left], [right]) => {
      const leftIndex = order.indexOf(left)
      const rightIndex = order.indexOf(right)
      return (leftIndex < 0 ? 99 : leftIndex) - (rightIndex < 0 ? 99 : rightIndex)
    })
    .map(([kind, paths]) => ({ kind, label: labels[kind] || 'Other sources', paths }))
})

const selectedWorkPath = computed(
  () => cliWorkspaces.value.find((path) => path.path === cliForm.working_dir) || null
)

const connectedGatewayCount = computed(
  () => agentProviders.value.filter((entry: any) => !entry.orphan).length
)

// The models the coding agent can use: the local model of the panel host
// and every model of a gateway that is connected to the agent.
const agentModelChoices = computed<any[]>(() => {
  const choices = Array.isArray(agentStatus.value.available_models)
    ? agentStatus.value.available_models.slice()
    : []
  return choices
})

function formatNumber(value: number) {
  return Number(value || 0).toLocaleString('en-US')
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

// ----------------------------------------------------------- Attachments
async function uploadAttachmentFiles(files: File[], target: 'chat' | 'cli') {
  if (!files.length) return
  const list = target === 'chat' ? chatAttachments : cliAttachments
  const uploading = target === 'chat' ? uploadingChat : uploadingCli
  uploading.value = true
  error.value = ''
  try {
    for (const file of files) {
      if (list.value.length >= maxAttachments) {
        notify(`At most ${maxAttachments} files may be attached to one message`)
        break
      }
      const form = new FormData()
      form.append('file', file)
      const uploaded = await apiFetch<any>('/ai/attachments', { method: 'POST', body: form })
      list.value.push(uploaded)
    }
  } catch (e: any) {
    fail(e)
  } finally {
    uploading.value = false
  }
}

function onChatFiles(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files || [])
  input.value = ''
  uploadAttachmentFiles(files, 'chat')
}

function onCliFiles(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files || [])
  input.value = ''
  uploadAttachmentFiles(files, 'cli')
}

// A screenshot pasted into the composer is uploaded the same way as a file
// chosen in the picker.
function onChatPaste(event: ClipboardEvent) {
  const files = Array.from(event.clipboardData?.files || [])
  if (!files.length) return
  event.preventDefault()
  uploadAttachmentFiles(files, 'chat')
}

function onCliPaste(event: ClipboardEvent) {
  const files = Array.from(event.clipboardData?.files || [])
  if (!files.length) return
  event.preventDefault()
  uploadAttachmentFiles(files, 'cli')
}

async function removeChatAttachment(att: any) {
  chatAttachments.value = chatAttachments.value.filter((item) => item.id !== att.id)
  try {
    await apiFetch(`/ai/attachments/${att.id}`, { method: 'DELETE' })
  } catch (e: any) {
    // The file is gone from the composer either way; a stale row is harmless.
  }
}

async function removeCliAttachment(att: any) {
  cliAttachments.value = cliAttachments.value.filter((item) => item.id !== att.id)
  try {
    await apiFetch(`/ai/attachments/${att.id}`, { method: 'DELETE' })
  } catch (e: any) {
    // Same as above: the chip is already removed.
  }
}

function switchSection(key: Section) {
  activeSection.value = key
  if (key === 'quota') loadQuota()
  if (key === 'models') loadModels()
  if (key === 'chatops') loadChatops()
  if (key === 'skills') loadSkills()
  if (key === 'settings') {
    loadSettings()
    loadAgent()
    loadAgentWorkPaths()
  }
  if (key === 'cli') {
    loadAgentProviders()
    loadAgentCli()
  }
}

async function loadOverview() {
  const ov = await apiFetch<any>('/ai/overview')
  overview.value = ov
  if (ov?.version) moduleVersion.value = ov.version
}

async function loadProviders() {
  providers.value = await apiFetch<any[]>('/ai/providers')
}

async function loadConversations() {
  conversations.value = await apiFetch<any[]>('/ai/conversations')
}

async function loadSkills() {
  skillsPayload.value = await apiFetch<any>('/ai/skills')
}

async function loadQuota() {
  quota.value = await apiFetch<any>('/ai/quota')
}

async function loadModels() {
  const res = await apiFetch<any>('/ai/models')
  models.value = res.providers || []
}

async function loadChatops() {
  chatops.value = await apiFetch<any>('/ai/chatops')
}

async function loadEngine() {
  const status = await apiFetch<any>('/ai/engine')
  engineStatus.value = { ...engineStatus.value, ...status }
}

async function loadLocalModels() {
  const res = await apiFetch<any>('/ai/models/local')
  localModels.value = res.models || []
  localModelEngine.value = res.engine || localModelEngine.value
}

async function loadDownloads() {
  const res = await apiFetch<any>('/ai/models/downloads')
  downloadJobs.value = res.jobs || []
  const running = downloadJobs.value.some(
    (job: any) => job.status === 'downloading' || job.status === 'queued'
  )
  if (running && !downloadTimer) {
    downloadTimer = setInterval(() => {
      loadDownloads().catch(() => {})
    }, 1500)
  } else if (!running && downloadTimer) {
    clearInterval(downloadTimer)
    downloadTimer = null
  }
}

async function loadAgent() {
  const status = await apiFetch<any>('/ai/agent')
  agentStatus.value = { ...agentStatus.value, ...status }
  agentForm.working_dir = status.working_dir || agentForm.working_dir
  agentForm.agent = status.agent || agentForm.agent
  agentForm.timeout = status.timeout || agentForm.timeout
  agentForm.model = status.agent_model || agentStatus.value.agent_model || ''
  savedAgentWorkPath.value = status.working_dir || ''
  agentDefaultsLoaded.value = true
  if (status.agent_model !== undefined) cliForm.model = status.agent_model || ''
  applyWorkPaths(cliWorkspaces.value)
}

// ------------------------------------------------------- OpenCode CLI
async function loadProviderPresets() {
  const res = await apiFetch<any>('/ai/providers/presets')
  providerPresets.value = res.presets || []
}

async function loadAgentProviders() {
  const res = await apiFetch<any>('/ai/agent/providers')
  const bound = (res.providers || []).map((entry: any) => ({ ...entry, orphan: false }))
  const configured = res.configured || []
  const boundIds = new Set(bound.map((entry: any) => entry.agent_provider_id))
  for (const entry of bound) {
    const current = configured.find(
      (candidate: any) => candidate.provider_id === entry.agent_provider_id
    )
    if (current) {
      entry.models = current.models || []
      entry.has_key = current.has_key
      entry.base_url = current.base_url || entry.base_url
    }
  }
  const orphaned = configured
    .filter((entry: any) => !boundIds.has(entry.provider_id))
    .map((entry: any) => ({
      ...entry,
      agent_provider_id: entry.provider_id,
      orphan: true,
      preset_id: entry.provider_id,
    }))
  agentProviders.value = [...bound, ...orphaned]
}

function applyWorkPaths(paths: any[]) {
  cliWorkspaces.value = Array.isArray(paths) ? paths : []
  if (!agentDefaultsLoaded.value) return
  const preferred = cliForm.working_dir || savedAgentWorkPath.value
  if (preferred) {
    const current = cliWorkspaces.value.find((path: any) => path.path === preferred)
    // Select the saved source as soon as its metadata is available. An
    // unavailable path stays visible instead of silently moving the agent to
    // another application.
    cliForm.working_dir = current ? current.path : preferred
    return
  }
  const fallback = cliWorkspaces.value.find((path: any) => path.exists) || cliWorkspaces.value[0]
  if (fallback) cliForm.working_dir = fallback.path
}

async function loadAgentWorkPaths() {
  const res = await apiFetch<any>('/ai/agent/workspaces')
  applyWorkPaths(res.workspaces || [])
}

async function loadAgentCli() {
  const res = await apiFetch<any>('/ai/agent/cli')
  cliInfo.value = { ...cliInfo.value, ...res }
  applyWorkPaths(res.workspaces || [])
  cliModels.value = res.models || []
}

async function connectAgentProvider() {
  if (!connectForm.preset_id) return
  busy.value = 'agent'
  error.value = ''
  let createdProviderId: number | null = null
  try {
    const preset = connectPreset.value
    const models = connectForm.models
      .split(',')
      .map((item) => item.trim())
      .filter(Boolean)
    const modelList = models.length ? models : preset?.models || []
    let providerId = connectForm.provider_id
    if (!providerId) {
      // Reconnect an already bound gateway through its existing panel row.
      // OpenCode identifies a gateway by its preset, so a second row with the
      // same preset would only overwrite the first one.
      const existing = agentProviders.value.find(
        (entry: any) => !entry.orphan && entry.agent_provider_id === connectForm.preset_id
      )
      providerId = existing?.provider_id || null
    }
    if (!providerId) {
      const created = await apiFetch<any>('/ai/providers', {
        method: 'POST',
        body: {
          name: `${preset?.label || connectForm.preset_id} · ${connectForm.preset_id}`,
          kind: preset?.kind === 'anthropic' ? 'anthropic' : 'openai',
          base_url: connectForm.base_url.trim() || preset?.base_url || '',
          api_key: connectForm.api_key.trim(),
          default_model: modelList[0] || '',
          models: modelList,
        },
      })
      providerId = created.id
      createdProviderId = created.id
    }
    const connected = await apiFetch<any>(`/ai/providers/${providerId}/agent/connect`, {
      method: 'POST',
      body: {
        preset_id: connectForm.preset_id,
        api_key: connectForm.api_key.trim(),
        base_url: connectForm.base_url.trim(),
        models: modelList,
      },
    })
    connectForm.api_key = ''
    connectForm.base_url = ''
    connectForm.models = ''
    showAgentConnectForm.value = false
    await Promise.all([loadAgentProviders(), loadAgentCli(), loadProviders()])
    notify(
      connected.agent_restarted === false
        ? `The gateway was saved, but the agent service could not restart: ${connected.agent_restart_error || 'unknown error'}`
        : 'The gateway is connected to the OpenCode agent'
    )
  } catch (e: any) {
    if (createdProviderId !== null) {
      try {
        await apiFetch(`/ai/providers/${createdProviderId}`, { method: 'DELETE' })
      } catch {
        // Keep the original connection error visible to the operator.
      }
    }
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function disconnectAgentProvider(entry: any) {
  if (!confirm(`Disconnect "${entry.preset_label || entry.name}" from the OpenCode agent?`)) return
  busy.value = 'agent'
  try {
    let disconnected: any
    if (entry.orphan) {
      disconnected = await apiFetch<any>(
        `/ai/agent/providers/${encodeURIComponent(entry.agent_provider_id)}`,
        { method: 'DELETE' }
      )
    } else {
      disconnected = await apiFetch<any>(`/ai/providers/${entry.provider_id}/agent/disconnect`, {
        method: 'POST',
      })
    }
    if (
      cliForm.model === entry.agent_provider_id ||
      cliForm.model.startsWith(`${entry.agent_provider_id}/`)
    ) {
      const status = await apiFetch<any>('/ai/agent')
      cliForm.model = status.agent_model || ''
    }
    await Promise.all([loadAgentProviders(), loadAgentCli(), loadProviders()])
    notify(
      disconnected.agent_restarted === false
        ? `The gateway was removed, but the agent service could not restart: ${disconnected.agent_restart_error || 'unknown error'}`
        : 'The gateway was disconnected'
    )
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function runCli(command: 'models' | 'run') {
  const attachments = command === 'run' ? [...cliAttachments.value] : []
  busy.value = 'cli'
  error.value = ''
  try {
    const res = await apiFetch<any>('/ai/agent/cli/run', {
      method: 'POST',
      body: {
        command,
        prompt: cliForm.prompt,
        model: cliForm.model,
        agent: cliForm.agent,
        working_dir: command === 'models' ? '' : cliForm.working_dir,
        session_id: cliForm.session_id,
        attachment_ids: attachments.map((att) => att.id),
      },
    })
    cliResult.value = {
      returncode: res.returncode,
      elapsed_seconds: res.elapsed_seconds,
      session_id: res.session_id || cliForm.session_id || '',
    }
    cliOutput.value = res.output || '(no output)'
    if (res.session_id) cliForm.session_id = res.session_id
    if (command === 'run') cliAttachments.value = []
    await loadAgentWorkPaths()
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

// A new session: the next run receives a fresh server-generated id.
function newCliSession() {
  cliForm.session_id = ''
  cliOutput.value = ''
  cliResult.value = { returncode: 0, elapsed_seconds: 0, session_id: '' }
  notify('The next run will start a new CLI session')
}

async function saveAgentDefaults() {
  if (!selectedWorkPath.value?.exists) return
  busy.value = 'agent'
  error.value = ''
  try {
    await apiFetch('/ai/agent', {
      method: 'PUT',
      body: {
        working_dir: cliForm.working_dir,
        model: cliForm.model,
        agent: cliForm.agent,
      },
    })
    agentForm.working_dir = cliForm.working_dir
    agentForm.agent = cliForm.agent
    await Promise.all([loadAgent(), loadAgentWorkPaths()])
    notify('The source folder, model and agent were saved for agent sessions')
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function loadSettings() {
  const s = await apiFetch<any>('/ai/settings')
  settingsForm.system_prompt = s.system_prompt || ''
  settingsForm.default_provider_id = s.default_provider_id ?? null
  settingsForm.default_model = s.default_model || ''
  settingsForm.temperature = s.temperature ?? 0.2
  settingsForm.max_iterations = s.max_iterations ?? 8
  settingsForm.history_limit = s.history_limit ?? 40
  settingsForm.chatops_enabled = s.chatops_enabled ?? true
  settingsForm.destructive_allowed = s.destructive_allowed ?? false
  settingsForm.lightweight_mode = s.lightweight_mode ?? true
  settingsForm.agentic_mode = s.agentic_mode ?? false
  settingsForm.quota_input_tokens = s.quota_input_tokens ?? 0
  settingsForm.quota_output_tokens = s.quota_output_tokens ?? 0
  settingsForm.quota_requests = s.quota_requests ?? 0
  settingsForm.quota_window_days = s.quota_window_days ?? 30
}

// The two modes answer the same request in different ways: the agent works
// with the source code, the local model only writes text. The backend
// refuses a plan that enables both, so the console keeps them apart.
function onAgenticModeChanged() {
  if (settingsForm.agentic_mode) settingsForm.lightweight_mode = false
}

function onLightweightModeChanged() {
  if (settingsForm.lightweight_mode) settingsForm.agentic_mode = false
}

async function loadAll() {
  busy.value = 'load'
  error.value = ''
  try {
    await Promise.all([
      loadOverview(),
      loadProviders(),
      loadConversations(),
      loadSkills(),
      loadQuota(),
      loadModels(),
      loadChatops(),
      loadSettings(),
      loadEngine(),
      loadLocalModels(),
      loadAgent(),
      loadAgentWorkPaths(),
      loadDownloads(),
      loadProviderPresets(),
      loadAgentProviders(),
    ])
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

// ---------------------------------------------------------------- Chat
function newChat() {
  currentConversationId.value = null
  messages.value = []
  chatInput.value = ''
}

function usePrompt(prompt: string) {
  chatInput.value = prompt
  sendMessage()
}

async function selectConversation(id: number) {
  currentConversationId.value = id
  try {
    const conv = await apiFetch<any>(`/ai/conversations/${id}`)
    messages.value = conv.messages || []
  } catch (e: any) {
    fail(e)
  }
}

async function deleteConversation(id: number) {
  try {
    await apiFetch(`/ai/conversations/${id}`, { method: 'DELETE' })
    if (currentConversationId.value === id) newChat()
    await loadConversations()
    notify('Chat deleted')
  } catch (e: any) {
    fail(e)
  }
}

async function sendMessage() {
  const text = chatInput.value.trim()
  const attachments = [...chatAttachments.value]
  if ((!text && !attachments.length) || sending.value || uploadingChat.value) return

  sending.value = true
  error.value = ''
  chatInput.value = ''
  messages.value.push({
    id: `local-${Date.now()}`,
    role: 'user',
    content: text || `(${attachments.length} attached file${attachments.length === 1 ? '' : 's'})`,
    attachments,
  })

  try {
    const res = await apiFetch<any>('/ai/chat', {
      method: 'POST',
      body: {
        conversation_id: currentConversationId.value,
        message: text,
        provider_id: selectedProviderId.value,
        model: selectedModel.value || '',
        chat_type: chatType.value,
        attachment_ids: attachments.map((att) => att.id),
      },
    })
    currentConversationId.value = res.conversation_id
    chatAttachments.value = []
    messages.value.push(res.message)
    await loadConversations()
  } catch (e: any) {
    fail(e)
  } finally {
    sending.value = false
  }
}

// ------------------------------------------------------------- Skills
async function importSkill(slug: string) {
  busy.value = 'import'
  try {
    await apiFetch('/ai/skills/import', { method: 'POST', body: { slug } })
    await loadSkills()
    notify('Skill pack imported')
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function toggleSkill(skill: any) {
  try {
    await apiFetch(`/ai/skills/${skill.id}`, {
      method: 'PUT',
      body: { is_enabled: !skill.is_enabled },
    })
    await loadSkills()
  } catch (e: any) {
    fail(e)
  }
}

async function removeSkill(skill: any) {
  try {
    await apiFetch(`/ai/skills/${skill.id}`, { method: 'DELETE' })
    await loadSkills()
    notify('Skill pack removed')
  } catch (e: any) {
    fail(e)
  }
}

// ---------------------------------------------------------- Providers
function openProviderModal(provider: any = null) {
  editingProviderId.value = provider?.id ?? null
  providerForm.name = provider?.name || ''
  providerForm.kind = provider?.kind || 'anthropic'
  providerForm.preset_id = provider?.agent?.preset_id || ''
  providerForm.api_key = ''
  providerForm.base_url = provider?.base_url || ''
  providerForm.default_model = provider?.default_model || ''
  providerForm.models = provider?.models || []
  providerForm.is_enabled = provider?.is_enabled ?? true
  providerForm.is_default = provider?.is_default ?? false
  showApiKey.value = false
  showProviderModal.value = true
}

function applyProviderPreset() {
  const preset = providerPresets.value.find((item) => item.id === providerForm.preset_id)
  if (!preset) return
  if (!providerForm.name.trim()) providerForm.name = preset.label
  providerForm.kind = preset.kind === 'anthropic' ? 'anthropic' : 'openai'
  providerForm.base_url = preset.base_url || ''
  providerForm.models = preset.models || []
  if (!providerForm.default_model) providerForm.default_model = (preset.models || [])[0] || ''
}

async function saveProvider() {
  if (!providerForm.name.trim()) {
    error.value = 'Provider name is required'
    return
  }
  busy.value = 'provider'
  try {
    const body: any = {
      name: providerForm.name.trim(),
      kind: providerForm.kind,
      base_url: providerForm.base_url.trim(),
      default_model: providerForm.default_model.trim(),
      models: providerForm.models || [],
      is_enabled: providerForm.is_enabled,
      is_default: providerForm.is_default,
    }
    if (providerForm.api_key.trim()) body.api_key = providerForm.api_key.trim()
    if (providerForm.preset_id) body.preset_id = providerForm.preset_id

    let saved: any
    if (editingProviderId.value) {
      saved = await apiFetch<any>(`/ai/providers/${editingProviderId.value}`, { method: 'PUT', body })
    } else {
      saved = await apiFetch<any>('/ai/providers', { method: 'POST', body })
    }
    showProviderModal.value = false
    await loadProviders()
    await loadOverview()
    await loadAgent()
    notify(providerMessage(saved, editingProviderId.value ? 'Provider updated' : 'Provider added'))
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

// The backend connects a gateway with an API key to the OpenCode agent and
// reports what it did in `agent_sync`. The operator sees the result, because
// the agent is what actually works with the hosted source code.
function providerMessage(saved: any, fallback: string): string {
  const sync = saved && typeof saved === 'object' ? saved.agent_sync : null
  if (!sync || typeof sync !== 'object') return fallback
  if (sync.agent_connected) {
    const model = String(sync.agent_model || '').trim()
    const providerId = String(sync.agent_provider_id || '').trim()
    const target = model || providerId
    return target
      ? `${fallback}. The OpenCode agent now works with ${target}.`
      : `${fallback}. The OpenCode agent now works with this gateway.`
  }
  if (sync.agent_key_updated) {
    return `${fallback}. The API key of the agent was updated.`
  }
  return fallback
}

async function deleteProvider(provider: any) {
  if (!confirm(`Delete provider "${provider.name}"? Its API key is removed with it.`)) return
  try {
    await apiFetch(`/ai/providers/${provider.id}`, { method: 'DELETE' })
    await loadProviders()
    await loadOverview()
    notify('Provider deleted')
  } catch (e: any) {
    fail(e)
  }
}

async function testProvider(provider: any) {
  busy.value = 'test'
  try {
    const res = await apiFetch<any>(`/ai/providers/${provider.id}/test`, { method: 'POST' })
    if (res.ok) notify(res.detail || 'Provider is reachable')
    else error.value = res.detail || 'Provider is not reachable'
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

// ------------------------------------------------------------ Settings
async function saveSettings() {
  busy.value = 'settings'
  try {
    await apiFetch('/ai/settings', { method: 'PUT', body: { ...settingsForm } })
    notify('AI settings saved')
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

// -------------------------------------------------------- Local engine
async function runEngineSelfTest() {
  busy.value = 'engine'
  error.value = ''
  try {
    const res = await apiFetch<any>('/ai/engine/self-test', { method: 'POST' })
    if (res.ok) {
      notify(`Local engine answered in ${res.elapsed_seconds}s: ${res.detail}`)
    } else {
      error.value = res.detail || 'The local engine did not answer.'
    }
    if (res.engine) engineStatus.value = { ...engineStatus.value, ...res.engine }
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function controlEngine(action: string) {
  busy.value = 'engine'
  error.value = ''
  try {
    const res = await apiFetch<any>(`/ai/engine/control?action=${action}`, { method: 'POST' })
    if (res.engine) engineStatus.value = { ...engineStatus.value, ...res.engine }
    if (res.ok) notify(`Local engine: ${action} succeeded`)
    else error.value = res.stderr || `The local engine could not be ${action}ed.`
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

// -------------------------------------------------------- Local models
async function searchHuggingface() {
  busy.value = 'hf'
  error.value = ''
  try {
    const res = await apiFetch<any>(`/ai/models/huggingface?query=${encodeURIComponent(hfQuery.value)}`)
    hfResults.value = res.results || []
    if (!hfResults.value.length) notify('No Hugging Face models matched that search.')
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function selectHfRepo(repo: string) {
  busy.value = 'hf'
  error.value = ''
  hfRepo.value = repo
  hfFiles.value = []
  try {
    const res = await apiFetch<any>(`/ai/models/huggingface/files?repo=${encodeURIComponent(repo)}`)
    hfFiles.value = res.files || []
    if (!hfFiles.value.length) error.value = 'This repository has no GGUF files.'
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function startModelDownload(filename: string) {
  busy.value = 'download'
  error.value = ''
  try {
    await apiFetch('/ai/models/download', {
      method: 'POST',
      body: { repo: hfRepo.value, filename },
    })
    notify(`Downloading ${filename} from Hugging Face`)
    await loadDownloads()
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function activateModel(name: string) {
  busy.value = `model:${name}`
  error.value = ''
  try {
    await apiFetch('/ai/models/local/activate', { method: 'POST', body: { name } })
    notify(`${name} is now the active model`)
    await Promise.all([loadLocalModels(), loadEngine(), loadAgent()])
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function removeModel(name: string) {
  if (!confirm(`Delete ${name} from this server?`)) return
  busy.value = `model:${name}`
  error.value = ''
  try {
    await apiFetch(`/ai/models/local/${encodeURIComponent(name)}`, { method: 'DELETE' })
    notify(`${name} was deleted`)
    await loadLocalModels()
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

// ---------------------------------------------------------- The agent
async function saveAgent() {
  busy.value = 'agent'
  error.value = ''
  try {
    await apiFetch('/ai/agent', {
      method: 'PUT',
      body: {
        working_dir: agentForm.working_dir,
        agent: agentForm.agent,
        timeout: agentForm.timeout,
        model: agentForm.model,
      },
    })
    notify('Agent settings saved')
    await loadAgent()
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function runAgentSelfTest() {
  busy.value = 'agent'
  error.value = ''
  try {
    const res = await apiFetch<any>('/ai/agent/self-test', { method: 'POST' })
    if (res.ok) notify(`The agent answered in ${res.elapsed_seconds}s: ${res.detail}`)
    else error.value = res.detail || 'The agent did not answer.'
    if (res.agent) agentStatus.value = { ...agentStatus.value, ...res.agent }
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

async function controlAgent(action: string) {
  busy.value = 'agent'
  error.value = ''
  try {
    const res = await apiFetch<any>(`/ai/agent/control?action=${action}`, { method: 'POST' })
    if (res.agent) agentStatus.value = { ...agentStatus.value, ...res.agent }
    if (res.ok) notify(`The agent: ${action} succeeded`)
    else error.value = res.stderr || `The agent could not be ${action}ed.`
    // The CLI console shows the state of the service as well.
    await loadAgentCli()
  } catch (e: any) {
    fail(e)
  } finally {
    busy.value = ''
  }
}

onMounted(loadAll)
</script>
