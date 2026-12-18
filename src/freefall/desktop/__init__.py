"""Freefall for Claude Desktop: the brain, its Windows client and an MCP
server in one process, started by Claude Desktop as a local extension.

Claude plans every step; the brain runs with no model (`fake:demo`, decider
`local`) as the safety gate and command router; the client captures the
screen, reads elements and sends input. See docs/claude-desktop.md.
"""
