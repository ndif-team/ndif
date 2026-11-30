"""Process-based sandbox: run user code in a separate process over a socket.

A ``runner`` process runs the user's traced block; the host spawns runners,
pools them, and drives the model for one over a Unix socket, sharing the
model's activations with it as GPU memory. Each request gets its own fresh
runner process, so state doesn't leak between requests. See ``ARCHITECTURE.md``.
"""
