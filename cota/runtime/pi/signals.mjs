/** Stop waiting on cancellation and consume the operation's eventual settlement. */
export function waitForSignal(signal, operation) {
  if (!signal) return operation();
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const cleanup = () => signal.removeEventListener('abort', onAbort);
    const onAbort = () => {
      cleanup();
      reject(signal.reason);
    };
    signal.addEventListener('abort', onAbort, {once: true});
    Promise.resolve().then(() => {
      signal.throwIfAborted();
      return operation();
    }).then(
      value => {cleanup(); resolve(value);},
      error => {cleanup(); reject(error);},
    );
  });
}
