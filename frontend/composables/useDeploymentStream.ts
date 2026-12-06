export type DeploymentLogStream = 'stdout' | 'stderr' | 'system'
export type DeploymentStatus = 'review' | 'approved' | 'deploying' | 'succeeded' | 'failed' | 'cancelled'
export type DeploymentTerminalStatus = 'succeeded' | 'failed' | 'cancelled'

export interface DeploymentConsoleLine {
  text: string
  stream: DeploymentLogStream
  timestamp: string
}

interface StreamPayload {
  line?: string
  done?: boolean
  returncode?: number
  status?: DeploymentStatus
  stream?: DeploymentLogStream
}

/**
 * Consumes the deployment runner's text/event-stream response. The runner is a
 * POST endpoint, so EventSource cannot be used here. Keeping the reader in a
 * composable also lets the operator explicitly cancel a deployment by
 * aborting its active request. Ordinary component disposal does not abort it.
 */
export function useDeploymentStream() {
  const lines = ref<DeploymentConsoleLine[]>([])
  const isRunning = ref(false)
  const isDone = ref(false)
  const error = ref('')
  const returnCode = ref<number | null>(null)
  const status = ref<DeploymentStatus | ''>('')
  const cancellationPending = ref(false)

  let controller: AbortController | null = null

  function appendLine(text: string, stream: DeploymentLogStream = 'stdout') {
    lines.value.push({
      text,
      stream,
      timestamp: new Date().toISOString(),
    })
  }

  function replaceLines(nextLines: DeploymentConsoleLine[]) {
    lines.value = [...nextLines]
  }

  function reset() {
    // Reset only clears the local console. It deliberately does not abort an
    // active request: the backend treats request cancellation as a deployment
    // cancellation and starts compensating cleanup.
    lines.value = []
    isRunning.value = false
    isDone.value = false
    error.value = ''
    returnCode.value = null
    status.value = ''
    cancellationPending.value = false
  }

  function stop() {
    if (isDone.value) return

    const wasRunning = isRunning.value
    controller?.abort()
    controller = null
    if (wasRunning) {
      // Aborting the request starts backend cleanup, but it does not mean the
      // deployment has reached a committed terminal state. The caller must
      // re-query the deployment and publish only the backend-confirmed state.
      cancellationPending.value = true
      appendLine('Cancellation requested; waiting for the backend to confirm the final status.', 'system')
    }
    isRunning.value = false
  }

  function confirmBackendStatus(nextStatus: DeploymentTerminalStatus) {
    status.value = nextStatus
    isDone.value = true
    cancellationPending.value = false
  }

  function parsePayload(raw: string): StreamPayload | null {
    try {
      const parsed = JSON.parse(raw)
      return parsed && typeof parsed === 'object' ? parsed as StreamPayload : null
    } catch {
      return null
    }
  }

  function consumeEvent(block: string) {
    const data = block
      .split(/\r?\n/)
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice(5).replace(/^ /, ''))
      .join('\n')

    if (!data) return

    const payload = parsePayload(data)
    if (!payload) {
      appendLine(data, 'stdout')
      return
    }

    if (typeof payload.line === 'string') {
      appendLine(payload.line, payload.stream || 'stdout')
    }

    if (payload.done) {
      isDone.value = true
      returnCode.value = typeof payload.returncode === 'number' ? payload.returncode : null
      if (payload.status) status.value = payload.status
      appendLine(
        `Deployment finished with exit code ${returnCode.value ?? 'unknown'}.`,
        returnCode.value === 0 ? 'system' : 'stderr',
      )
    }
  }

  async function start(deploymentId: number | string, approvedPlanHash: string) {
    if (isRunning.value) {
      throw new Error('A deployment stream is already active.')
    }
    reset()
    controller = new AbortController()
    isRunning.value = true
    appendLine(`Starting deployment ${deploymentId}…`, 'system')

    const { apiBase, authHeaders } = useApi()
    const auth = useAuthStore()

    try {
      const response = await fetch(`${apiBase}/deployments/${encodeURIComponent(String(deploymentId))}/deploy`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Accept': 'text/event-stream',
          'Content-Type': 'application/json',
          ...authHeaders('POST'),
        },
        body: JSON.stringify({ approved_plan_hash: approvedPlanHash }),
        signal: controller.signal,
      })

      if (!response.ok) {
        const rawBody = await response.text()
        let detail = rawBody || response.statusText || 'Deployment failed to start'
        try {
          const parsed = JSON.parse(rawBody)
          if (typeof parsed?.detail === 'string') detail = parsed.detail
          else if (parsed?.detail) detail = JSON.stringify(parsed.detail)
        } catch {
          // The raw response is already a useful error message.
        }

        if (response.status === 401) {
          auth.clearSession()
          await navigateTo('/login')
        }

        throw new Error(detail)
      }

      const reader = response.body?.getReader()
      if (!reader) throw new Error('The deployment log stream is not available in this browser.')

      const decoder = new TextDecoder()
      let buffer = ''

      while (true) {
        const { done, value } = await reader.read()
        if (done) break

        buffer += decoder.decode(value, { stream: true })

        // SSE events are separated by a blank line. Accept both LF and CRLF
        // encodings while keeping incomplete events in the buffer.
        let separator = buffer.match(/\r?\n\r?\n/)
        while (separator?.index !== undefined) {
          const block = buffer.slice(0, separator.index)
          buffer = buffer.slice(separator.index + separator[0].length)
          consumeEvent(block)
          separator = buffer.match(/\r?\n\r?\n/)
        }
      }

      buffer += decoder.decode()
      if (buffer.trim()) consumeEvent(buffer)

      if (!isDone.value) {
        appendLine('The deployment stream ended before reporting a final result.', 'system')
        error.value = 'The deployment stream ended unexpectedly.'
      }
    } catch (err: any) {
      if (err?.name === 'AbortError') {
        return
      }
      const message = err?.message || 'Deployment stream failed.'
      error.value = message
      appendLine(`[ERROR] ${message}`, 'stderr')
    } finally {
      isRunning.value = false
      controller = null
    }
  }

  return {
    lines,
    isRunning,
    isDone,
    error,
    returnCode,
    status,
    cancellationPending,
    appendLine,
    replaceLines,
    reset,
    stop,
    confirmBackendStatus,
    start,
  }
}
