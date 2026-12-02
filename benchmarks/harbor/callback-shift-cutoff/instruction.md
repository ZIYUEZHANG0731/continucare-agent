# Keep overdue callbacks in the nurse handoff

A nurse opens the shift workspace near the end of a follow-up day. A patient's check-in is scheduled to close at 17:00 Shanghai time. At 17:05, before the periodic worker has run, the terminal transfers the case to the incoming nurse. The worker eventually opens a callback, but the transfer has missed that work. The shift workspace cannot tell whether the incoming nurse acted on it.

Fix the server-side follow-up flow in `/app`. A transfer to a different nurse must capture still-open callbacks for the case as of the assignment. A missed check-in whose cutoff has elapsed is due at that instant, including the exact cutoff. The terminal and incoming nurse should see the same pending callback immediately, regardless of whether the worker ran at the cutoff. The existing shift-window view should report it as open work.

Use the existing transfer and callback workflow. Recording a real callback attempt must start the handoff for that same task and the assigned nurse. Repeating a transfer or a callback with the same request details must preserve its original result, including after restarting the application with the same database. The former nurse loses access to the transferred case and its callback receipts.

A transfer before the cutoff does not inherit work that first becomes due later. A completed on-time check-in does not create a callback. Transferring one case must leave other cases and the periodic worker's health entry alone. Keep the current HTTP contracts and persistent task and receipt records compatible. Use the synthetic local application data only.
