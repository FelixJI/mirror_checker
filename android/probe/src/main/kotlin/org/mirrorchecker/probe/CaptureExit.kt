package org.mirrorchecker.probe

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.withContext

/** 清理在 IO 执行，取消回调仍在原调用线程执行。 */
suspend fun finishAbortedCapture(attempt: DiagnosticSessionStore.Attempt?, onFinish: () -> Unit) {
    withContext(NonCancellable) {
        try {
            if (attempt != null) withContext(Dispatchers.IO) { attempt.discard() }
        } finally {
            onFinish()
        }
    }
}
