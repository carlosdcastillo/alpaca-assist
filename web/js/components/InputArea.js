/**
 * InputArea - Handles user input, model selection, and message submission
 */
class InputArea {
  constructor(api) {
    this.api = api;

    // DOM elements
    this.sendBtn = document.getElementById("send-btn");
    this.stopBtn = document.getElementById("stop-btn");
    this.attachBtn = document.getElementById("attach-btn");
    this.approvalBtn = document.getElementById("auto-approve-btn");
    this.modelSelect = document.getElementById("toolbar-model");
    this.statusEl = document.getElementById("input-status");

    // Image attachment strip elements
    this.imageStrip = document.getElementById("image-attachment-strip");
    this.imageCountLabel = document.getElementById("image-count-label");
    this.clearImagesBtn = document.getElementById("clear-images-btn");

    this.markdownInput = new MarkdownInput("markdown-input-container", {
      placeholder: "Type your message... (Ctrl+Enter to send)",
      getHistory: () =>
        Array.from(
          document.querySelectorAll(
            "#chat-container > .question[data-raw-text]",
          ),
        ).filter((question) => question.dataset.rawText.trim()),
      onSend: (text) => {
        if (this.isStreaming) {
          this.setStatus(
            "Draft saved here — send it when the current task finishes",
          );
          return;
        }
        if (this.onSendCallback) {
          this.onSendCallback(text, [...this.attachedImages]);
        }
        this.markdownInput.clear();
        this.attachedImages = [];
        this._updateAttachButton();
      },
    });

    // State
    this.isStreaming = false;
    this.isConnected = false;
    this.attachedImages = [];
    this.onSendCallback = null;
    this.onStopCallback = null;
    this._connectionIndicator = document.getElementById("connection-indicator");

    this._bindEvents();
  }

  /**
   * Bind event handlers
   */
  _bindEvents() {
    // Send button click
    this.sendBtn.addEventListener("click", () => {
      this._sendMessage();
    });

    // Stop button click
    this.stopBtn.addEventListener("click", () => {
      if (this.onStopCallback) {
        this.onStopCallback();
      }
    });

    // Attach button - open file dialog for images
    this.attachBtn.addEventListener("click", () => {
      this._attachImages();
    });

    // Clear images button
    if (this.clearImagesBtn) {
      this.clearImagesBtn.addEventListener("click", () => {
        this._clearAttachedImages();
      });
    }

    this.approvalBtn?.addEventListener("click", () => {
      this.activeTab.autoApprove = this.activeTab.autoApprove === false;
      this._refreshApproval();
    });

    // Model selection change
    this.modelSelect.addEventListener("change", async () => {
      this._refreshApproval();
      const model = this.modelSelect.value;
      if (model) {
        await this.api.set_model(model);
      }
    });
  }

  /**
   * Send the current message
   */
  _sendMessage() {
    if (this.isStreaming) {
      this.setStatus(
        "Draft saved here — send it when the current task finishes",
      );
      return;
    }
    const text = this.markdownInput.getValue().trim();
    if (!text) return;

    // Clear input
    this.markdownInput.clear();

    // Call send callback
    if (this.onSendCallback) {
      this.onSendCallback(text, [...this.attachedImages]);
    }

    // Clear attached images
    this.attachedImages = [];
    this._updateAttachButton();
  }

  /**
   * Add the selected images to the pending list.
   */
  async _attachImages() {
    // Don't allow attaching while streaming
    if (this.isStreaming) {
      this.setStatus("Cannot attach images while streaming");
      setTimeout(() => this.setStatus(""), 3000);
      return;
    }

    try {
      const tab = this.activeTab;
      const result = await this.api.attach_image();

      // User cancelled the dialog
      if (result.cancelled) {
        return;
      }

      if (!result.success) {
        this.setStatus(`Error: ${result.error || "Failed to attach image"}`);
        setTimeout(() => this.setStatus(""), 3000);
        return;
      }

      const { images, error } = result;
      if (tab !== this.activeTab) {
        tab?.draft?.images.push(...images);
        return;
      }
      this.attachedImages.push(...images);
      this._updateAttachButton();
      const summary =
        images.length === 1 ? images[0].filename : `${images.length} images`;
      this.setStatus(
        `Attached: ${summary}${error ? `; skipped ${error}` : ""}`,
      );
      setTimeout(() => this.setStatus(""), 3000);
    } catch (e) {
      console.error("Error attaching image:", e);
      this.setStatus("Error attaching image");
      setTimeout(() => this.setStatus(""), 3000);
    }
  }

  /**
   * Clear all attached images
   */
  _clearAttachedImages() {
    this.attachedImages = [];
    this._updateAttachButton();
    this.setStatus("Images cleared");
    setTimeout(() => this.setStatus(""), 2000);
  }

  /**
   * Set the send callback
   */
  onSend(callback) {
    this.onSendCallback = callback;
  }

  /**
   * Set the stop callback
   */
  onStop(callback) {
    this.onStopCallback = callback;
  }

  /**
   * Set streaming state
   */
  setConnectionStatus(connected) {
    this.isConnected = connected;
    if (this._connectionIndicator) {
      this._connectionIndicator.classList.remove(
        "connection-ok",
        "connection-error",
        "connection-checking",
      );
      this._connectionIndicator.classList.add(
        connected ? "connection-ok" : "connection-error",
      );
      this._connectionIndicator.title = connected
        ? "API connected"
        : "API unreachable — check the proxy is running";
    }
    if (!this.isStreaming) {
      this.sendBtn.disabled = !connected;
    }
  }

  setStreaming(isStreaming, stopping = false) {
    this.isStreaming = isStreaming;
    this.sendBtn.disabled = isStreaming || !this.isConnected;
    this.stopBtn.disabled = !isStreaming || !!stopping;
    // Keep the composer editable so another thought can be drafted while an
    // offloaded task runs. Sending remains disabled until the current turn ends.
    this.markdownInput.setDisabled(false);

    if (isStreaming) {
      this.markdownInput.setPlaceholder(
        "Draft your next message while this task runs…",
      );
    } else {
      this.markdownInput.setPlaceholder(
        "Type your message... (Ctrl+Enter to send)",
      );
    }
  }

  /**
   * Set status message
   */
  setStatus(message) {
    this.statusEl.textContent = message;
  }

  /**
   * Update attach button state and image strip visibility
   */
  _updateAttachButton() {
    // Keep the icon when showing or clearing the attachment count.
    this.attachBtn.innerHTML =
      '<img class="toolbar-icon attach-light" src="icons/toolbar/attach.svg" alt="" width="20" height="20">' +
      '<img class="toolbar-icon attach-dark" src="icons/toolbar/attach_dark.svg" alt="" width="20" height="20">';
    if (this.attachedImages.length > 0) {
      this.attachBtn.append(` ${this.attachedImages.length}`);
    }

    // Update image attachment strip
    if (this.imageStrip && this.imageCountLabel) {
      if (this.attachedImages.length > 0) {
        this.imageCountLabel.textContent = `📎 ${this.attachedImages.length} image(s)`;
        this.imageStrip.classList.remove("hidden");
      } else {
        this.imageStrip.classList.add("hidden");
      }
    }
  }

  /**
   * Populate model dropdown
   */
  async loadModels() {
    try {
      const result = await this.api.get_models();
      this.setConnectionStatus(result.connected !== false);
      if (result.success) {
        this._populateModels(result.models);
      }
    } catch (e) {
      console.error("Failed to load models:", e);
      this.setConnectionStatus(false);
    }
  }

  setActiveTab(tab) {
    if (tab !== this.activeTab) {
      if (this.activeTab) {
        this.activeTab.draft = {
          text: this.getValue(),
          images: this.attachedImages,
        };
      }
      this.activeTab = tab;
      this.setValue(tab?.draft?.text ?? "");
      this.attachedImages = tab?.draft?.images ?? [];
      if (tab) delete tab.draft;
      this._updateAttachButton();
    }
    this._refreshApproval();
  }

  _refreshApproval() {
    if (!this.approvalBtn) return;
    const cli = /^(claude-code|codex)\//.test(this.modelSelect.value);
    this.approvalBtn.classList.toggle("hidden", !this.activeTab || !cli);
    const enabled = this.activeTab?.autoApprove !== false;
    this.approvalBtn.setAttribute("aria-pressed", String(enabled));
    this.approvalBtn.textContent = `Auto-approve: ${enabled ? "On" : "Off"}`;
  }

  /**
   * Populate model select dropdown
   */
  _populateModels(models) {
    const currentValue = this.modelSelect.value;

    this.modelSelect.innerHTML = "";

    if (models.length === 0) {
      const option = document.createElement("option");
      option.textContent = "No models available";
      option.value = "";
      this.modelSelect.appendChild(option);
      this._refreshApproval();
      return;
    }

    for (const model of models) {
      const option = document.createElement("option");
      option.value = model;
      option.textContent = model;
      this.modelSelect.appendChild(option);
    }

    // Restore selection if possible
    if (currentValue && models.includes(currentValue)) {
      this.modelSelect.value = currentValue;
    }
    this._refreshApproval();
  }

  /**
   * Set selected model
   */
  setSelectedModel(model) {
    if (model && this.modelSelect.querySelector(`option[value="${model}"]`)) {
      this.modelSelect.value = model;
      this._refreshApproval();
    }
  }

  /**
   * Focus the input
   */
  focus() {
    this.markdownInput.focus();
  }

  /**
   * Get input value
   */
  getValue() {
    return this.markdownInput.getValue();
  }

  /**
   * Set input value
   */
  setValue(text) {
    this.markdownInput.setValue(text);
  }

  restoreMessage(text, images) {
    const draft = this.getValue();
    this.setValue(draft ? `${text}\n${draft}` : text);
    this.attachedImages.unshift(...images);
    this._updateAttachButton();
    this.focus();
  }

  /**
   * Clear input
   */
  clear() {
    this.markdownInput.clear();
    this.attachedImages = [];
    this._updateAttachButton();
  }
}

// Export for use in app.js
window.InputArea = InputArea;
