/** Conversation delivery primitive, defined with Pi's own AgentTool schema. */
import {Type} from '@earendil-works/pi-ai';

export function createSendFilesTool(execute, limits = {}) {
  if (!limits || typeof limits !== 'object' || Array.isArray(limits))
    throw new Error('File limits must be an object');
  const maxFileBytes = limits.max_file_bytes ?? 20 * 1024 * 1024;
  const maxAttachments = limits.max_attachments ?? 8;
  if (![maxFileBytes, maxAttachments].every(value => Number.isSafeInteger(value) && value > 0))
    throw new Error('File limits must be positive safe integers');
  return {
    name: 'send_files', label: 'Send files',
    description: `Send one to ${maxAttachments} existing workspace files as a separate message in the current conversation. Maximum per file: ${maxFileBytes} bytes. Reduce and recheck oversized files first. This call copies the files and commits the attachment message with any optional text for delivery. Success confirms submission only. A final text reply is a separate message. Avoid resending the files, repeating the caption, or claiming confirmed receipt.`,
    parameters: Type.Object({
      paths: Type.Array(Type.String({minLength: 1}), {minItems: 1, maxItems: maxAttachments}),
      text: Type.Optional(Type.String({maxLength: 32768})),
    }, {additionalProperties: false}),
    execute,
  };
}
