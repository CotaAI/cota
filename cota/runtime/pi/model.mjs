/** Official Pi provider stream; Cota retains observations and durable acknowledgments. */
import {stream as streamCompletions} from '@earendil-works/pi-ai/api/openai-completions';
import {stream as streamResponses} from '@earendil-works/pi-ai/api/openai-responses';
import {createAssistantMessageEventStream, isContextOverflow} from '@earendil-works/pi-ai';
import {PublicTextGuard} from './output.mjs';
import {waitForSignal} from './signals.mjs';

export function nativeModel(model, provider) {
  const responses = provider.api === 'openai-responses';
  return {...model, id: provider.model || model.id, name: provider.model || model.id,
    api: responses ? 'openai-responses' : 'openai-completions',
    baseUrl: provider.baseUrl || 'https://api.openai.com/v1',
    input: provider.vision ? ['text', 'image'] : ['text'],
    reasoning: responses ? Boolean(provider.reasoningEffort && provider.reasoningEffort !== 'none')
      : provider.thinking === true || provider.thinking === 'enabled'};
}

// Provider errors can quote arbitrary response bodies. Never include credentials,
// URLs, or the rest of a provider error body in ordinary IPC observations.
function safeError(error, provider) {
  let message = String(error?.message ?? error ?? 'Model request failed');
  if (provider.apiKey) message = message.split(provider.apiKey).join('[redacted]');
  message = message.replace(/Bearer\s+\S+/gi, 'Bearer [redacted]');
  return message.split('\n')[0].slice(0, 500);
}

export async function nativeStream({model, provider, context, purpose = 'dialogue',
  contextBudget, maxTokens = model.maxTokens, streamOptions = {}, toolChoice, rpc, signal,
  notify = async () => {}, onComplete = () => {}}) {
  const {request_id, debug} = await waitForSignal(signal, () => rpc('model_begin', {purpose, model: model.id,
    ...(contextBudget ? {contextBudget} : {})}));
  const output = createAssistantMessageEventStream();
  output.requestId = request_id;
  const began = performance.now();
  const transport = {attempts: [], first_text_ms: null, timeout_seconds: provider.timeoutSeconds ?? 180, max_retries: provider.maxRetries ?? 0};
  const controller = new AbortController();
  let timedOut = false;
  const abort = () => controller.abort(signal?.reason);
  if (signal?.aborted) abort();
  else signal?.addEventListener('abort', abort, {once: true});
  const timeoutMs = (provider.timeoutSeconds ?? 180) * 1000;
  const timer = setTimeout(() => {timedOut = true; controller.abort(new Error('Model request timed out'));}, timeoutMs);
  // AbortSignal alone stops HTTP, but cannot interrupt an awaited Python hook
  // or stdout write. Those waits consume the same total request deadline.
  const bounded = promise => new Promise((resolve, reject) => {
    const interrupted = () => reject(controller.signal.reason ?? new Error('Aborted'));
    if (controller.signal.aborted) {interrupted(); Promise.resolve(promise).catch(() => {}); return;}
    controller.signal.addEventListener('abort', interrupted, {once: true});
    Promise.resolve(promise).then(resolve, reject).finally(() =>
      controller.signal.removeEventListener('abort', interrupted));
  });
  const visible = purpose === 'dialogue';
  const publicText = new PublicTextGuard();
  const notification = phase => visible ? notify('stream', {request_id, phase}) : Promise.resolve();
  void (async () => {
    let partial, overflow = false, completionSent = false;
    try {
      await bounded(notification('start'));
      controller.signal.throwIfAborted();
      const messages = context.messages;
      controller.signal.throwIfAborted();
      const responses = model.api === 'openai-responses';
      const streamModel = responses ? streamResponses : streamCompletions;
      const stream = streamModel(model, {messages, tools: context.tools}, {
        ...streamOptions,
        ...(responses && model.reasoning ? {reasoningEffort: provider.reasoningEffort} : {}),
        apiKey: provider.apiKey, signal: controller.signal, timeoutMs, maxRetries: provider.maxRetries ?? 0,
        maxTokens, ...(toolChoice ? {toolChoice} : {}),
        fetch: async (url, init) => {
          const previous = transport.attempts.at(-1);
          if (previous) previous.status = 'retried';
          const attempt = {number: transport.attempts.length + 1, started_ms: Math.round(performance.now() - began), status: 'running'};
          transport.attempts.push(attempt);
          await bounded(rpc('model_observation', {request_id, kind: 'transport', transport: structuredClone(transport)}));
          try {
            const response = await fetch(url, init);
            attempt.status_code = response.status;
            attempt.status = response.status >= 400 ? 'http_error' : 'receiving';
            attempt.headers_ms = Math.round(performance.now() - began);
            await bounded(rpc('model_observation', {request_id, kind: 'transport', transport: structuredClone(transport)}));
            return response;
          } catch (error) {
            attempt.error_type = error?.name || 'Error';
            throw error;
          }
        },
        onPayload: async payload => {
          if (responses) {
            // Replay provider reasoning with Cota's own transcript and store:false.
            if (!payload.include?.includes('reasoning.encrypted_content'))
              payload.include = [...(payload.include ?? []), 'reasoning.encrypted_content'];
            if (provider.reasoningEffort === 'none') payload.reasoning = {effort: 'none'};
          } else {
            if (provider.reasoningEffort != null) payload.reasoning_effort = provider.reasoningEffort;
            if (provider.thinking != null)
              payload.thinking = typeof provider.thinking === 'object' ? provider.thinking :
                {type: typeof provider.thinking === 'string' ? provider.thinking : provider.thinking ? 'enabled' : 'disabled'};
          }
          if (debug) await bounded(rpc('model_observation', {request_id, kind: 'request', request: payload}));
        },
      });
      const iterator = stream[Symbol.asyncIterator]();
      for (;;) {
        const next = await bounded(iterator.next());
        if (next.done) break;
        const event = next.value;
        partial = event.partial ?? partial;
        if (event.type === 'text_delta') {
          transport.first_text_ms ??= Math.round(performance.now() - began);
          const text = publicText.push(event.delta);
          if (visible && text) await bounded(notify('stream', {request_id, phase: 'delta', text}));
        }
        if (event.type === 'error') {
          overflow = isContextOverflow(event.error, model.contextWindow);
          throw new Error(event.error.errorMessage || 'Model request failed');
        }
        if (event.type === 'done') {
          controller.signal.throwIfAborted();
          const message = event.message;
          transport.response_ready_ms = Math.round(performance.now() - began);
          if (transport.attempts.length) transport.attempts.at(-1).status = 'completed';
          // Once submitted, Python owns this request's terminal transition,
          // even if cancellation interrupts the acknowledgment.
          completionSent = true;
          await bounded(rpc('model_complete', {request_id, message, duration_ms: Math.round(performance.now() - began), transport}));
          const accepted = await bounded(onComplete(message)) ?? message;
          const tail = publicText.finish();
          if (visible && tail) await bounded(notify('stream', {request_id, phase: 'delta', text: tail}));
          await bounded(notification(accepted.cotaOutputError ? 'error' : 'end'));
          output.push({...event, message: accepted, reason: accepted.stopReason});
        } else output.push(event);
      }
    } catch (error) {
      const error_type = timedOut ? 'TimeoutError' : controller.signal.aborted ? 'AbortError'
        : overflow ? 'ContextOverflowError' : error?.name || 'Error';
      const message = timedOut ? 'Model request timed out' : safeError(error, provider);
      const attempt = transport.attempts.at(-1);
      if (attempt && !['http_error', 'completed'].includes(attempt.status))
        Object.assign(attempt, {status: controller.signal.aborted ? 'interrupted' : 'failed', error_type});
      if (!completionSent) {
        const failure = rpc('model_failed', {request_id, error_type, error: message,
          duration_ms: Math.round(performance.now() - began), transport});
        try {await bounded(failure);} catch { /* Cota also finalizes outstanding observations when the run ends. */ }
      }
      try {await bounded(notification('error'));} catch { /* The bridge may already be disconnected. */ }
      output.push({type: 'error', reason: controller.signal.aborted ? 'aborted' : 'error', error: {
        ...partial, role: 'assistant', content: [], cotaModelError: !signal?.aborted, cotaErrorType: error_type,
        cotaRequestId: request_id,
        ...(overflow && !controller.signal.aborted ? {cotaContextOverflow: true} : {}),
        api: model.api, provider: model.provider, model: model.id,
        stopReason: controller.signal.aborted ? 'aborted' : 'error',
        errorMessage: timedOut ? 'Model request timed out' : `Native model request failed (request=${request_id}, type=${error_type})`, timestamp: Date.now(),
      }});
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
    }
  })();
  return output;
}
