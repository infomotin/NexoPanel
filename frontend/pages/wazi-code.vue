<template>
  <div class="p-5">
    <div class="mb-4">
      <h1 class="text-sm font-bold text-slate-900">Wazi-Code Editor</h1>
      <p class="text-xs text-slate-500">Access and manage your Wazi-Code deployment environment.</p>
    </div>
    
    <div class="rounded border border-slate-200 bg-white p-6 shadow-sm">
      <p class="text-sm text-slate-700 mb-4">Wazi-Code is an integrated development environment.</p>
      <a href="https://github.com/DiyonGamage/Wazi-Code" target="_blank" class="np-btn-primary">
        Visit Wazi-Code Repository
      </a>
      <div class="mt-6">
        <h2 class="text-xs font-bold text-slate-900 mb-2">Instructions</h2>
        <ul class="list-disc pl-4 text-xs text-slate-600 space-y-1">
          <li>Ensure Wazi-Code is installed on the server.</li>
          <li>Configure the environment variables if required.</li>
          <li>Access the interface through the web server.</li>
        </ul>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
definePageMeta({ layout: 'default' })
</script>
