#!/bin/bash
# Start a persistent ssh-agent and add the xiaomi_termux key.
# Run this once per Windows session. Type the passphrase when asked.
# After that, SSH works without the passphrase until reboot or agent death.

AGENT_ENV="$HOME/.ssh/agent/env"
mkdir -p "$HOME/.ssh/agent"

# Check if agent is already running and key is loaded
if [ -f "$AGENT_ENV" ]; then
    source "$AGENT_ENV" >/dev/null 2>&1
    if ssh-add -l >/dev/null 2>&1; then
        echo "Agent already running and key loaded."
        echo "Socket: $SSH_AUTH_SOCK"
        exit 0
    fi
    # Agent is dead or key not loaded; clean up stale socket
    echo "Agent socket stale. Starting fresh..."
fi

# Start new agent
eval "$(ssh-agent -s)" >/dev/null
echo "export SSH_AUTH_SOCK=$SSH_AUTH_SOCK" > "$AGENT_ENV"
echo "export SSH_AGENT_PID=$SSH_AGENT_PID" >> "$AGENT_ENV"

# Add key (will prompt for passphrase)
ssh-add "$HOME/.ssh/xiaomi_termux"
if [ $? -eq 0 ]; then
    echo "Key added. Agent PID: $SSH_AGENT_PID"
    echo "Socket: $SSH_AUTH_SOCK"
else
    echo "Failed to add key. Agent may still be running."
    exit 1
fi