/** Execute a delegated task with its own Pi transcript and a bounded tool loop. */
import {Agent} from '@earendil-works/pi-agent-core';
import {createInitialSystemMessage, toToolDeclaration} from '@earendil-works/pi-ai';
import {convertToLlm} from '@earendil-works/pi-coding-agent';
import {hasToolProtocol} from './output.mjs';
import {waitForSignal} from './signals.mjs';

export async function runSubagent({task, systemPrompt, model, tools, stream, signal,
  timeoutMs = 45000, maxTurns = 8, maxToolCalls = 14}) {
  const deadline = AbortSignal.timeout(timeoutMs);
  const scope = signal ? AbortSignal.any([signal, deadline]) : deadline;
  const expires = performance.now() + timeoutMs;
  const remaining = () => Math.max(1, Math.floor(expires - performance.now()));
  const system = createInitialSystemMessage(systemPrompt, tools.map(toToolDeclaration));
  const scopedTools = tools.map(tool => ({...tool, execute: (id, args, _signal, onUpdate) =>
    tool.execute(id, args, scope, onUpdate, {timeoutMs: remaining()}),
  }));
  let turns = 0, toolCalls = 0, final;
  const agent = new Agent({
    initialState: {model, tools: scopedTools, messages: [system, {role: 'user', content: task, timestamp: Date.now()}]},
    convertToLlm,
    toolExecution: 'sequential',
    beforeToolCall: async () => {
      scope.throwIfAborted();
      if (turns >= maxTurns - 1 || toolCalls >= maxToolCalls)
        return {block: true, reason: 'Delegated tool budget reached. Return the evidence already found.'};
      toolCalls++;
    },
    streamFn: (requestModel, context, options) =>
      waitForSignal(scope, () => stream(requestModel, context, {...options, signal: scope}, {
        timeoutMs: remaining(),
        finalTurn: turns >= maxTurns - 1 || toolCalls >= maxToolCalls,
      })),
    finishTurn: ({message}) => {
      turns++;
      if (hasToolProtocol(message)) return {action: 'end'};
      if (message.stopReason === 'stop' && !message.content.some(block => block.type === 'toolCall'))
        final = message.content.filter(block => block.type === 'text').map(block => block.text).join('\n').trim();
      if (turns >= maxTurns) return {action: 'end'};
    },
  });
  const abort = () => agent.abort();
  scope.addEventListener('abort', abort, {once: true});
  try {
    scope.throwIfAborted();
    await agent.continue();
    signal?.throwIfAborted();
    if (deadline.aborted) return {status: 'timeout'};
    const last = agent.state.messages.findLast(message => message.role === 'assistant');
    if (agent.state.errorMessage || ['error', 'aborted'].includes(last?.stopReason))
      return {status: 'failed'};
    if (final && final.length <= 3500) return {status: 'completed', text: final};
    return {status: turns >= maxTurns ? 'limited' : 'incomplete'};
  } catch (error) {
    signal?.throwIfAborted();
    if (deadline.aborted) return {status: 'timeout'};
    throw error;
  } finally {
    scope.removeEventListener('abort', abort);
  }
}
