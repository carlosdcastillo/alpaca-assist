/**
 * ChatDisplay Unit Tests
 */

// Set up global mocks BEFORE requiring ChatDisplay
global.marked = {
  Renderer: jest.fn().mockImplementation(function () {
    this.code = jest.fn().mockReturnValue("<pre><code>code</code></pre>");
  }),
  parse: jest.fn().mockImplementation((text) => `<p>${text}</p>`),
  setOptions: jest.fn(),
};

global.DOMPurify = {
  sanitize: jest.fn().mockImplementation((html) => html),
  addHook: jest.fn(),
};

global.hljs = {
  highlight: jest.fn().mockReturnValue({ value: "<span>highlighted</span>" }),
  getLanguage: jest.fn().mockReturnValue(true),
};

global.renderMathInElement = jest.fn();

require("../../../web/js/utils/imageResult.js");

// Load the module - this populates window.ChatDisplay
require("../../../web/js/components/ChatDisplay.js");
require("../../../web/js/components/ToolFolds.js");
require("../../../web/js/utils/timeFormat.js");
require("../../../web/js/app.js");

describe("ChatDisplay", () => {
  let ChatDisplay;
  let ImageResultUtils;
  let chatDisplay;
  let container;

  beforeAll(() => {
    // Get the class from window after require() populated it
    ChatDisplay = window.ChatDisplay;
    ImageResultUtils = window.ImageResultUtils;

    // Verify the source file was modified correctly
    if (!ChatDisplay) {
      throw new Error(
        "window.ChatDisplay is undefined. " +
          'Add "window.ChatDisplay = ChatDisplay;" to the end of web/js/components/ChatDisplay.js',
      );
    }
  });

  beforeEach(() => {
    window.ImageResultUtils = ImageResultUtils;
    ImageResultUtils.clear();
    let imageId = 0;
    URL.createObjectURL = jest.fn(() => `blob:image-${++imageId}`);
    URL.revokeObjectURL = jest.fn();
    // Set up DOM
    document.body.innerHTML = `
      <div id="chat-container"></div>
      <div id="status-text" title="/workspace">Chat statistics</div>
    `;
    container = document.getElementById("chat-container");
    window.Helpers = {
      copyToClipboard: jest.fn().mockResolvedValue(true),
    };
    window.app = {
      currentTabId: "tab-1",
      setStatusMessage: jest.fn(),
    };
    window.pythonAPI = {
      open_link: jest.fn().mockResolvedValue({ success: true }),
    };

    chatDisplay = new ChatDisplay("chat-container");
  });

  afterEach(() => {
    document.body.innerHTML = "";
    jest.clearAllMocks();
  });

  it("keeps Pack progress visible before tool details and through refresh", async () => {
    const tab = { isPack: true };
    Object.defineProperties(container, {
      scrollHeight: { get: () => 800 + container.children.length * 150 },
      clientHeight: { value: 300 },
    });
    container.scrollTop = 500;
    const app = Object.assign(Object.create(window.AlpacaApp.prototype), {
      currentTabId: "pack",
      chatDisplay,
      tabManager: {
        getTab: () => tab,
        setTabOffline() {},
        setTabActivity() {},
        setTabStreaming() {},
      },
      inputArea: { setStreaming() {} },
      api: {
        get_conversation_state: async () => ({ success: true, state: {} }),
      },
      _startStatusTicker() {},
      _updateStatusBar() {},
      _renderConversationState() {},
    });
    app.onStreamingStart("pack", 3);
    expect(container.querySelector(".agent-activity")).toHaveTextContent(
      "Working remotely",
    );
    expect(container.scrollTop).toBe(container.scrollHeight);
    container.scrollTop = 0;
    app.onAgentActivity("pack", 3, { state: "tool", tool: "Bash" });
    expect(container.scrollTop).toBe(0);
    expect(container.querySelectorAll(".agent-activity")).toHaveLength(1);
    expect(container.querySelector(".agent-activity")).toHaveTextContent(
      "Bash",
    );
    await app.onPackStateSynced("pack");
    expect(container.querySelector(".agent-activity")).toHaveTextContent(
      "Bash",
    );

    const refresh = app.onPackStateSynced("pack");
    app.onTurnTiming("pack", 3, { wall_ms: 1000 });
    await refresh;
    expect(container.querySelector(".agent-activity")).toBeNull();

    // A quick Stop rebuilds history before it unlocks the composer.
    app.onStreamingStart("pack", 4);
    tab.isStreaming = true;
    tab.userSend = {
      started: performance.now(),
      request: Promise.resolve({ success: true }),
      images: [],
    };
    app.api.stop_streaming = async () => ({ success: true });
    app.api.pop_conversation = async () => ({
      success: true,
      popped: true,
      question: "Edit me",
    });
    app.inputArea.getValue = () => "";
    app.inputArea.restoreMessage = jest.fn();
    app.updatePoller = { flush: async () => app.onTurnTiming("pack", 4, {}) };
    await app._onStopStreaming();
    expect(app.inputArea.restoreMessage).toHaveBeenCalledWith("Edit me", []);
    expect(container.querySelector(".answer-wrapper")).toBeNull();

    // The resend reuses the popped index. Pack can stream before it replies.
    app.api.send_message = async () => ({ success: true, answer_index: 4 });
    app._scheduleStatusUpdate = jest.fn();
    const resend = app._onSendMessage("Edited", []);
    app.onStreamingStart("pack", 4);
    for (const content of ["First", " second. "]) {
      app.onContentUpdate("pack", { type: "text", answer_index: 4, content });
    }
    expect(container.querySelector(".answer-wrapper")).toBeNull();
    await resend;
    expect(container.querySelectorAll(".answer-wrapper")).toHaveLength(1);
    expect(
      container.querySelector(".question + .answer-wrapper"),
    ).toHaveTextContent("First second.");
    app.onTurnTiming("pack", 4, { wall_ms: 500 });
  });

  it.each(["legacy", "graph"])(
    "restores %s history in order at the bottom, then respects live scroll position",
    (format) => {
      const app = Object.create(window.AlpacaApp.prototype);
      app.chatDisplay = chatDisplay;
      Object.defineProperties(container, {
        scrollHeight: { get: () => container.children.length * 300 },
        clientHeight: { value: 200 },
      });
      const chatState =
        format === "legacy"
          ? { questions: ["First", "Second"], answers: ["Alpha", "Beta"] }
          : {
              graph: {
                active_node_id: "a2",
                nodes: {
                  q1: { role: "user", content: "First", parent_id: null },
                  a1: { role: "assistant", content: "Alpha", parent_id: "q1" },
                  q2: { role: "user", content: "Second", parent_id: "a1" },
                  a2: { role: "assistant", content: "Beta", parent_id: "q2" },
                  unused: {
                    role: "assistant",
                    content: "Inactive branch",
                    parent_id: "q1",
                  },
                },
              },
            };

      app._renderConversationState({ chat_state: chatState });

      expect(
        [
          ...container.querySelectorAll(".message-content, .answer-segment"),
        ].map((el) => el.textContent),
      ).toEqual(["First", "Alpha", "Second", "Beta"]);
      expect(container.scrollTop).toBe(container.scrollHeight);
      container.scrollTop = 0;
      chatDisplay.appendContent({
        type: "content",
        content: " continued",
        answer_index: 1,
        is_done: true,
      });
      expect(container.scrollTop).toBe(0);
      expect(container.querySelector(".answer-1")).toHaveTextContent(
        "Beta continued",
      );

      container.scrollTop = container.scrollHeight - container.clientHeight;
      chatDisplay.appendContent({
        type: "content",
        content: " at bottom",
        answer_index: 1,
        is_done: true,
      });
      expect(container.scrollTop).toBe(container.scrollHeight);
    },
  );

  it.each(["legacy", "graph"])(
    "pages %s history without replacing live answers or blocking new messages",
    async (format) => {
      jest.useFakeTimers();
      try {
        const app = Object.create(window.AlpacaApp.prototype);
        app.chatDisplay = chatDisplay;
        const questions = Array.from({ length: 65 }, (_, i) => `Question ${i}`);
        const answers = questions.map((_, i) => `Answer ${i}`);
        const nodes = {};
        questions.forEach((content, i) => {
          nodes[`q${i}`] = {
            role: "user",
            content,
            parent_id: i ? `a${i - 1}` : null,
          };
          nodes[`a${i}`] = {
            role: "assistant",
            content: answers[i],
            parent_id: `q${i}`,
          };
        });
        nodes.inactive = {
          role: "assistant",
          content: "Not on active path",
          parent_id: "q0",
        };
        Object.defineProperty(container, "scrollHeight", {
          get: () => container.children.length * 100,
        });
        app._renderConversationState({
          chat_state:
            format === "legacy"
              ? { questions, answers }
              : { graph: { nodes, active_node_id: "a64" } },
        });
        const visibleQuestions = () =>
          [...container.querySelectorAll(".question")].map(
            (el) => el.dataset.rawText,
          );
        expect(visibleQuestions()).toEqual(questions.slice(35));
        const latest = container.querySelector(".answer-64");
        container.scrollTop = 125;
        container.querySelector(".history-loader button").click();
        expect(
          container.querySelector(".history-loader button"),
        ).toBeDisabled();

        // Let loading begin, then interact before the rest of the page renders.
        await jest.advanceTimersToNextTimerAsync();
        expect(visibleQuestions().length).toBeGreaterThan(30);
        expect(visibleQuestions().length).toBeLessThan(60);
        expect(
          container.querySelector(".history-loader button"),
        ).toBeDisabled();

        // A new question and streaming answer can arrive between history turns.
        chatDisplay.addQuestion("A new message");
        chatDisplay.appendContent({
          type: "content",
          content: "Live\n\n",
          answer_index: 65,
        });
        container.scrollTop = 125;
        await jest.runAllTimersAsync();
        expect(visibleQuestions()).toEqual([
          ...questions.slice(5),
          "A new message",
        ]);
        expect(container.querySelector(".answer-64")).toBe(latest);
        expect(container.querySelector(".answer-65")).toHaveTextContent("Live");
        expect(container.scrollTop).toBe(125);
        expect(chatDisplay.currentAnswerIndex).toBe(65);

        container.querySelector(".history-loader button").click();
        await jest.runAllTimersAsync();
        expect(visibleQuestions()).toEqual([...questions, "A new message"]);
        expect(
          container.querySelector(".history-loader button"),
        ).not.toBeVisible();
        expect(container.querySelector(".history-loader")).toHaveTextContent(
          "All earlier messages loaded",
        );

        // A pending batch must not write into a replacement conversation.
        chatDisplay.clear();
        app._renderConversationState({ chat_state: { questions, answers } });
        container.querySelector(".history-loader button").click();
        chatDisplay.clear();
        app._renderConversationState({
          chat_state: { questions: ["Other tab"], answers: ["Other answer"] },
        });
        await jest.runAllTimersAsync();
        expect(visibleQuestions()).toEqual(["Other tab"]);
      } finally {
        jest.useRealTimers();
      }
    },
  );

  describe("initialization", () => {
    it("should store container reference", () => {
      expect(chatDisplay.container).toBe(container);
    });

    it("should have empty answer buffers", () => {
      expect(chatDisplay.answerBuffers.size).toBe(0);
    });

    it("should have empty pending folds", () => {
      expect(chatDisplay.pendingFolds.size).toBe(0);
    });

    it("should have empty injected folds", () => {
      expect(chatDisplay.injectedFolds.size).toBe(0);
    });

    it("should not be streaming initially", () => {
      expect(chatDisplay.isStreaming).toBe(false);
    });

    it("should have current answer index of -1", () => {
      expect(chatDisplay.currentAnswerIndex).toBe(-1);
    });

    it.each([
      "../README.md",
      "http://example.com/docs",
      "https://example.com/docs",
    ])(
      "should preview the Markdown link destination %s in the status bar",
      (href) => {
        container.innerHTML = `<a href="${href}">documentation</a>`;
        const link = container.querySelector("a");
        const status = document.getElementById("status-text");

        link.dispatchEvent(new MouseEvent("mouseover", { bubbles: true }));

        expect(status.textContent).toBe(`Open: ${href}`);
        expect(status.title).toBe(href);

        link.dispatchEvent(new MouseEvent("mouseout", { bubbles: true }));

        expect(status.textContent).toBe("Chat statistics");
        expect(status.title).toBe("/workspace");
      },
    );

    it.each(["../README.md", "http://example.com", "https://example.com"])(
      "should open the Markdown link destination %s outside the WebView",
      (href) => {
        container.innerHTML = `<a href="${href}">documentation</a>`;
        const click = new MouseEvent("click", {
          bubbles: true,
          cancelable: true,
        });

        const useDefaultNavigation = container
          .querySelector("a")
          .dispatchEvent(click);

        expect(useDefaultNavigation).toBe(false);
        expect(window.pythonAPI.open_link).toHaveBeenCalledWith("tab-1", href);
      },
    );

    it.each(["alpaca://conv/42", "alpaca://video/video-1"])(
      "should leave the internal link %s to its existing handler",
      (href) => {
        container.innerHTML = `<a href="${href}">internal link</a>`;

        container.querySelector("a").click();

        expect(window.pythonAPI.open_link).not.toHaveBeenCalled();
      },
    );

    it("should copy literal HTML from a sanitized fenced code block", async () => {
      const renderer = marked.setOptions.mock.calls.at(-1)[0].renderer;
      const source = '<main class="demo">Hello & goodbye</main>';
      hljs.getLanguage.mockReturnValueOnce(false);
      container.innerHTML = renderer.code({ text: source, lang: "html" });
      const button = container.querySelector(".copy-btn");

      expect(button.hasAttribute("onclick")).toBe(false);
      button.click();
      await Promise.resolve();

      expect(window.Helpers.copyToClipboard).toHaveBeenCalledWith(source);
      expect(button.textContent).toBe("Copied!");
    });
  });

  describe("addQuestion", () => {
    it("should create question element", () => {
      chatDisplay.addQuestion("Hello?");

      const question = container.querySelector(".message.question");
      expect(question).not.toBeNull();
    });

    it("should set User role", () => {
      chatDisplay.addQuestion("Hello?");

      const role = container.querySelector(".message-role");
      expect(role.textContent).toBe("User");
    });

    it("should render question content", () => {
      chatDisplay.addQuestion("Hello?");

      const content = container.querySelector(".message-content");
      expect(content).not.toBeNull();
    });

    it("should render LaTeX in question content", () => {
      chatDisplay.addQuestion("Inline $x^2$ math");

      expect(renderMathInElement).toHaveBeenCalledWith(
        expect.any(HTMLElement),
        expect.objectContaining({ throwOnError: false }),
      );
    });

    it("should include images if provided", () => {
      chatDisplay.addQuestion("Hello?", ["data:image/png;base64,abc123"]);

      const images = container.querySelector(".message-images");
      expect(images).not.toBeNull();
      expect(images.querySelector("img").loading).toBe("lazy");
      expect(images.querySelector("img").decoding).toBe("async");
    });

    it("follows image growth at the bottom but not after scrolling up", () => {
      let height = 1000;
      Object.defineProperties(container, {
        scrollHeight: { get: () => height },
        clientHeight: { value: 400 },
      });
      chatDisplay.addQuestion("Screenshot", ["data:image/png;base64,QUJDRA=="]);
      const image = container.querySelector("img");
      height = 1600;
      image.dispatchEvent(new Event("load"));
      expect(container.scrollTop).toBe(1600);

      container.scrollTop = 100;
      container.dispatchEvent(new Event("scroll"));
      height = 2200;
      image.dispatchEvent(new Event("load"));
      expect(container.scrollTop).toBe(100);
    });

    it("titles a call fold with its tool and the argument that says what it did", () => {
      const title = (call) => {
        const fold = document.createElement("tool-fold");
        fold.setAttribute("data-type", "call");
        fold.setBody(JSON.stringify({ tool_call: call }));
        container.append(fold);
        return fold.shadowRoot.querySelector(".fold-title").textContent;
      };

      expect(
        title({
          name: "Bash",
          arguments: { description: "Count", command: "wc -l\n  notes.txt" },
        }),
      ).toBe("Tool Call: Bash · wc -l notes.txt");
      expect(
        title({
          name: "mcp__alpaca-pack-tasks__list_pack_targets",
          arguments: {},
        }),
      ).toBe("Tool Call: alpaca-pack-tasks · list_pack_targets");
      // Ordinary models may send arguments as a JSON string.
      expect(
        title({ name: "read_file", arguments: '{"path": "a.py", "n": 3}' }),
      ).toBe("Tool Call: read_file · a.py");
      // A command is text, never markup.
      expect(
        title({ name: "shell", arguments: { command: "echo <b>hi</b>" } }),
      ).toBe("Tool Call: shell · echo <b>hi</b>");
      expect(container.querySelector("b")).toBeNull();
    });

    it("loads a folded screenshot only when opened and preserves it on moves", () => {
      const fold = document.createElement("tool-fold");
      fold.setAttribute("data-type", "result");
      fold.setBody(
        "@@ALPACA_IMAGE_RESULT@@image/png@@ALPACA_FIELD@@QUJDRA==@@ALPACA_FIELD@@Preview",
      );
      container.append(fold);
      expect(fold.shadowRoot.querySelector("img")).toBeNull();

      fold.expand();
      const image = fold.shadowRoot.querySelector("img");
      expect(image.src).toBe("blob:image-1");
      expect(image.alt).toBe("Preview");
      fold.collapse();
      fold.expand();
      container.prepend(fold);
      expect(fold.shadowRoot.querySelector("img")).toBe(image);
      expect(fold.shadowRoot.querySelector(".fold-body")).toHaveClass(
        "expanded",
      );

      fold.collapse();
      fold.setBody(
        "@@ALPACA_IMAGE_RESULT@@image/png@@ALPACA_FIELD@@Rk9PRA==@@ALPACA_FIELD@@Updated",
      );
      fold.expand();
      expect(fold.shadowRoot.querySelector("img").alt).toBe("Updated");
    });

    it("should open an attached image in a full-size overlay", () => {
      chatDisplay.addQuestion("See this", ["data:image/png;base64,abc123"]);
      const image = container.querySelector(".message-images img");

      image.click();

      expect(chatDisplay.imageOverlay.classList).toContain("active");
      expect(chatDisplay.imageOverlay.getAttribute("aria-hidden")).toBe(
        "false",
      );
      expect(chatDisplay.imageOverlayImage.src).toBe(image.src);
    });

    it("should close the full-size image overlay with Escape", () => {
      chatDisplay.addQuestion("See this", ["data:image/png;base64,abc123"]);
      container.querySelector(".message-images img").click();

      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));

      expect(chatDisplay.imageOverlay.classList).not.toContain("active");
      expect(chatDisplay.imageOverlay.getAttribute("aria-hidden")).toBe("true");
      expect(chatDisplay.imageOverlayImage.hasAttribute("src")).toBe(false);
    });
  });

  describe("appendContent", () => {
    it("should update current answer index", () => {
      chatDisplay.appendContent({
        type: "content",
        content: "Hello",
        answer_index: 5,
      });

      expect(chatDisplay.currentAnswerIndex).toBe(5);
    });

    it("should skip tool_call updates", () => {
      const consoleSpy = jest.spyOn(console, "log").mockImplementation();

      chatDisplay.appendContent({
        type: "tool_call",
        content: '{"tool": "test"}',
        answer_index: 0,
      });

      expect(chatDisplay.answerBuffers.size).toBe(0);
      consoleSpy.mockRestore();
    });

    it("should skip tool_result updates", () => {
      const consoleSpy = jest.spyOn(console, "log").mockImplementation();

      chatDisplay.appendContent({
        type: "tool_result",
        content: "Result",
        answer_index: 0,
      });

      expect(chatDisplay.answerBuffers.size).toBe(0);
      consoleSpy.mockRestore();
    });

    it("should handle progress updates", () => {
      chatDisplay.appendContent({
        type: "progress",
        content: "🔧 Working...",
        answer_index: 0,
      });

      const progress = container.querySelector(".progress-indicator");
      expect(progress).not.toBeNull();
    });

    it("should handle error updates", () => {
      chatDisplay.appendContent({
        type: "error",
        content: "Error occurred",
        answer_index: 0,
      });

      const error = container.querySelector(".error-message");
      expect(error).not.toBeNull();
      expect(error.textContent).toBe("Error occurred");
    });

    it("should create answer wrapper for content", () => {
      chatDisplay.appendContent({
        type: "content",
        content: "Hello world",
        answer_index: 0,
      });

      const wrapper = container.querySelector(".answer-wrapper");
      expect(wrapper).not.toBeNull();
    });

    it("should create answer header", () => {
      chatDisplay.appendContent({
        type: "content",
        content: "Hello world",
        answer_index: 0,
      });

      const header = container.querySelector(".answer-header");
      expect(header).not.toBeNull();
    });

    it("should set Assistant role", () => {
      chatDisplay.appendContent({
        type: "content",
        content: "Hello world",
        answer_index: 0,
      });

      const role = container.querySelector(".answer-role");
      expect(role.textContent).toBe("Assistant");
    });

    it("should not put a Copy Markdown button on each answer", () => {
      chatDisplay.appendContent({
        type: "content",
        content: "Hello world",
        answer_index: 0,
      });

      const button = container.querySelector(".answer-copy-btn");
      expect(button).toBeNull();
    });

    it("should create answer segment", () => {
      chatDisplay.appendContent({
        type: "content",
        content: "Hello world",
        answer_index: 0,
      });

      const segment = container.querySelector(".answer-segment");
      expect(segment).not.toBeNull();
    });
  });

  describe("appendToAnswerBuffer", () => {
    it("should create buffer for new answer index", () => {
      chatDisplay.appendToAnswerBuffer(0, "Hello", false);

      expect(chatDisplay.answerBuffers.has(0)).toBe(true);
    });

    it("should accumulate content in buffer", () => {
      chatDisplay.appendToAnswerBuffer(0, "Hello", false);
      chatDisplay.appendToAnswerBuffer(0, " World", false);

      const bufferData = chatDisplay.answerBuffers.get(0);
      expect(bufferData.buffer).toBe("Hello World");
    });

    it("should render content to DOM", () => {
      chatDisplay.appendToAnswerBuffer(0, "Hello world", true);

      const segment = container.querySelector(".answer-segment");
      expect(segment).not.toBeNull();
    });

    it("should render display and inline LaTeX in answers", () => {
      chatDisplay.appendToAnswerBuffer(
        0,
        "$$I \\propto \\frac{1}{\\lambda^4}$$ and \\(x^2\\)",
        true,
      );

      expect(renderMathInElement).toHaveBeenCalledWith(
        expect.any(HTMLElement),
        {
          delimiters: [
            { left: "$$", right: "$$", display: true },
            { left: "\\[", right: "\\]", display: true },
            { left: "\\(", right: "\\)", display: false },
          ],
          throwOnError: false,
          strict: false,
        },
      );
    });

    it("should retain unchanged rendered formula nodes across stream updates", () => {
      const formula = (text) => `
        <span class="math-wrapper">
          <span class="katex-display"><span class="katex">
            <annotation encoding="application/x-tex">${text}</annotation>
          </span></span>
        </span>`;
      const segment = document.createElement("div");
      segment.innerHTML = `<p>First ${formula("x^2")}</p>`;
      const originalWrapper = segment.querySelector(".math-wrapper");
      const next = document.createElement("div");
      next.innerHTML = `<p>First ${formula("x^2")} and more text</p>`;

      chatDisplay._updateRenderedContent(segment, next);

      expect(segment.querySelector(".math-wrapper")).toBe(originalWrapper);
      expect(segment.textContent).toContain("and more text");
    });

    it("should replace a formula node when its source changes", () => {
      const segment = document.createElement("div");
      segment.innerHTML =
        '<span class="old"><span class="katex"><annotation encoding="application/x-tex">x</annotation></span></span>';
      const oldWrapper = segment.querySelector(".old");
      const next = document.createElement("div");
      next.innerHTML =
        '<span class="new"><span class="katex"><annotation encoding="application/x-tex">x^2</annotation></span></span>';

      chatDisplay._updateRenderedContent(segment, next);

      expect(segment.querySelector(".old")).toBeNull();
      expect(segment.querySelector(".new")).not.toBe(oldWrapper);
    });

    it("should preserve bracketed math delimiters through Markdown rendering", () => {
      chatDisplay.appendToAnswerBuffer(0, "\\[x^2\\] and \\(y^2\\)", true);

      const segment = container.querySelector(".answer-segment");
      expect(segment.textContent).toContain("\\[x^2\\] and \\(y^2\\)");
    });

    it("should not alter math-like delimiters inside code", () => {
      const text = "`\\(inline\\)`\n```text\n\\[block\\]\n```";

      expect(chatDisplay._protectMath(text)).toEqual({
        protectedText: text,
        formulas: new Map(),
      });
    });

    it("should protect multiline display math before Markdown adds breaks", () => {
      const math = "$$\ne^{ix} = \\cos(x) + i\\sin(x)\n$$";
      const { protectedText, formulas } = chatDisplay._protectMath(math);

      expect(protectedText).toBe("ALPACA_MATH_TOKEN_0_END");
      expect(formulas.get(protectedText)).toBe(math);
    });

    it("should leave currency ranges as ordinary prose", () => {
      const text = "Plans cost $50 to $99, or $50-$99, per month.";

      expect(chatDisplay._protectMath(text)).toEqual({
        protectedText: text,
        formulas: new Map(),
      });
    });

    it("should not treat bold Markdown prices as math", () => {
      const text =
        "Retail is **$10,050**. Unworn examples sell for **$11,500 to $13,000**.";

      expect(chatDisplay._protectMath(text)).toEqual({
        protectedText: text,
        formulas: new Map(),
      });
    });

    it("should leave price-heavy prose unchanged even around Markdown emphasis", () => {
      const text =
        "**Retail:** about $11,800 **on the Oyster** and **$12,000** on the Jubilee. " +
        "The secondary market is about $17k to $19k versus $20k to $27k.";

      expect(chatDisplay._protectMath(text)).toEqual({
        protectedText: text,
        formulas: new Map(),
      });
    });

    it("should not pair numeric currency with a later dollar after math-like prose", () => {
      const text = "Revenue rose from $5 million + fees to $10 million.";

      expect(chatDisplay._protectMath(text)).toEqual({
        protectedText: text,
        formulas: new Map(),
      });
    });

    it("should normalize single-dollar formulas to unambiguous delimiters", () => {
      const { protectedText, formulas } = chatDisplay._protectMath(
        "Energy is $E = mc^2$ and position is $x$.",
      );

      expect(protectedText).toBe(
        "Energy is ALPACA_MATH_TOKEN_0_END and position is ALPACA_MATH_TOKEN_1_END.",
      );
      expect(Array.from(formulas.values())).toEqual([
        "\\(E = mc^2\\)",
        "\\(x\\)",
      ]);
    });

    it("should leave bare dollar amounts as prose", () => {
      const text = "The fee is $50$ before tax.";

      expect(chatDisplay._protectMath(text)).toEqual({
        protectedText: text,
        formulas: new Map(),
      });
    });

    it("should require explicit delimiters for numeric-leading formulas", () => {
      const text = "Use $2x + 1$ or \\(2x + 1\\).";
      const { protectedText, formulas } = chatDisplay._protectMath(text);

      expect(protectedText).toBe("Use $2x + 1$ or ALPACA_MATH_TOKEN_0_END.");
      expect(Array.from(formulas.values())).toEqual(["\\(2x + 1\\)"]);
    });

    it("should track last render length", () => {
      chatDisplay.appendToAnswerBuffer(0, "Hello world", true);

      const bufferData = chatDisplay.answerBuffers.get(0);
      expect(bufferData.lastRenderLength).toBe(11);
    });

    it("should replace a same-answer video reference with a player", async () => {
      const parsed = {
        mimeType: "video/webm",
        locator: "demo",
        size: 10,
        description: "demo",
      };
      window.app = { currentTabId: "tab-1" };
      window.VideoResultUtils = {
        parse: jest.fn().mockReturnValue(parsed),
        load: jest.fn().mockResolvedValue("blob:demo"),
        clear: jest.fn(),
      };
      chatDisplay.registerToolResult(0, "video-1", "video marker");
      const segment = document.createElement("div");
      segment.innerHTML =
        '<a href="alpaca://video/video-1">Feature demonstration</a>';
      container.appendChild(segment);

      chatDisplay._hydrateInlineVideoRefs(segment, 0);
      await Promise.resolve();

      const video = segment.querySelector("video");
      expect(video).not.toBeNull();
      expect(video.src).toBe("blob:demo");
      expect(video.controls).toBe(true);
      expect(segment.textContent).toContain("Feature demonstration");
      expect(window.VideoResultUtils.load).toHaveBeenCalledWith(
        "tab-1",
        parsed,
      );
    });

    it("falls back to positional matching for a wrong-id video ref", async () => {
      const parsed = {
        mimeType: "video/webm",
        locator: "demo",
        size: 10,
        description: "demo",
      };
      window.app = { currentTabId: "tab-1" };
      window.VideoResultUtils = {
        parse: jest.fn().mockReturnValue(parsed),
        load: jest.fn().mockResolvedValue("blob:demo"),
        clear: jest.fn(),
      };
      chatDisplay.registerToolResult(
        0,
        "internal_view_video_14",
        "video marker",
      );
      const segment = document.createElement("div");
      segment.innerHTML =
        '<a href="alpaca://video/2">Feature demonstration</a>';
      container.appendChild(segment);

      chatDisplay._hydrateInlineVideoRefs(segment, 0);
      await Promise.resolve();

      expect(window.VideoResultUtils.load).toHaveBeenCalledWith(
        "tab-1",
        parsed,
      );
    });

    it("should copy only the selected text as Markdown", async () => {
      chatDisplay.appendToAnswerBuffer(0, "Before bold text after", true);
      const segment = container.querySelector(".answer-segment");
      segment.innerHTML = "<p>Before <strong>bold text</strong> after</p>";

      const selectedText = segment.querySelector("strong").firstChild;
      const range = document.createRange();
      range.selectNodeContents(selectedText);
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);

      const copied = await chatDisplay.copySelectionAsMarkdown();

      expect(window.Helpers.copyToClipboard).toHaveBeenCalledWith(
        "**bold text**",
      );
      expect(copied).toBe(true);
    });

    it("should not copy the whole answer when there is no selection", async () => {
      chatDisplay.appendToAnswerBuffer(0, "Whole answer", true);
      window.getSelection().removeAllRanges();

      const copied = await chatDisplay.copySelectionAsMarkdown();

      expect(window.Helpers.copyToClipboard).not.toHaveBeenCalled();
      expect(copied).toBe(false);
    });

    it("resolves a same-answer alpaca image reference", () => {
      const result =
        "@@ALPACA_IMAGE_RESULT@@image/png@@ALPACA_FIELD@@QUJDRA==@@ALPACA_FIELD@@Preview";
      chatDisplay.registerToolResult(0, "shot-1", result);

      expect(
        chatDisplay._resolveInlineImageRefs(
          "![Preview](alpaca://image/shot-1)",
          0,
        ),
      ).toBe("![Preview](blob:image-1)");
      expect(
        chatDisplay._resolveInlineImageRefs(
          "![Again](alpaca://image/shot-1)",
          0,
        ),
      ).toBe("![Again](blob:image-1)");
    });

    it("falls back to positional matching when the model uses a wrong id", () => {
      const result =
        "@@ALPACA_IMAGE_RESULT@@image/png@@ALPACA_FIELD@@QUJDRA==@@ALPACA_FIELD@@Preview";
      chatDisplay.registerToolResult(0, "internal_view_image_12", result);

      expect(
        chatDisplay._resolveInlineImageRefs("![Preview](alpaca://image/1)", 0),
      ).toBe("![Preview](blob:image-1)");
    });

    it("matches multiple wrong-id image refs to results in registration order", () => {
      const first =
        "@@ALPACA_IMAGE_RESULT@@image/png@@ALPACA_FIELD@@AAAA@@ALPACA_FIELD@@First";
      const second =
        "@@ALPACA_IMAGE_RESULT@@image/png@@ALPACA_FIELD@@BBBB@@ALPACA_FIELD@@Second";
      chatDisplay.registerToolResult(0, "internal_view_image_12", first);
      chatDisplay.registerToolResult(0, "internal_view_image_13", second);

      expect(
        chatDisplay._resolveInlineImageRefs(
          "![One](alpaca://image/1) ![Two](alpaca://image/2)",
          0,
        ),
      ).toBe("![One](blob:image-1) ![Two](blob:image-2)");
    });

    it("loads a gated image result and re-renders the reference", async () => {
      const placeholder =
        "[Output truncated: 1 lines / 40000 bytes total — showing first 1 lines (4.0 KB).\n" +
        "Full output saved to: /tmp/alpaca_assist_tool_outputs/tab-1/shot.txt\n" +
        "Use the read_file_range tool to inspect another slice of it.]";
      const fullResult =
        "@@ALPACA_IMAGE_RESULT@@image/png@@ALPACA_FIELD@@QUJDRA==@@ALPACA_FIELD@@Preview";
      window.app = { currentTabId: "tab-1" };
      window.pythonAPI = {
        get_gated_tool_output: jest.fn().mockResolvedValue({
          success: true,
          content: fullResult,
        }),
      };
      chatDisplay.registerToolResult(0, "shot-1", placeholder);
      chatDisplay.appendToAnswerBuffer(
        0,
        "![Preview](alpaca://image/shot-1)",
        true,
      );

      await chatDisplay.gatedToolResultLoads.get("0:shot-1");

      expect(window.pythonAPI.get_gated_tool_output).toHaveBeenCalledWith(
        "tab-1",
        placeholder,
      );
      expect(chatDisplay.answerToolResults.get(0).get("shot-1")).toBe(
        fullResult,
      );
      expect(marked.parse).toHaveBeenLastCalledWith("![Preview](blob:image-1)");
    });

    it("loads a gated video result before hydrating it", async () => {
      const placeholder =
        "[Output truncated: 1 lines / 40000 bytes total\n" +
        "Full output saved to: /tmp/alpaca_assist_tool_outputs/tab-1/video.txt\n]";
      const fullResult =
        "@@ALPACA_VIDEO_RESULT@@video/webm@@ALPACA_FIELD@@locator" +
        "@@ALPACA_FIELD@@6@@ALPACA_FIELD@@Demo";
      window.app = { currentTabId: "tab-1" };
      window.pythonAPI = {
        get_gated_tool_output: jest.fn().mockResolvedValue({
          success: true,
          content: fullResult,
        }),
      };
      window.VideoResultUtils = {
        parse: jest.fn((content) =>
          content === fullResult ? { mimeType: "video/webm" } : null,
        ),
        load: jest.fn().mockResolvedValue("blob:demo"),
        clear: jest.fn(),
      };
      chatDisplay.registerToolResult(0, "video-1", placeholder);
      const segment = document.createElement("div");
      segment.innerHTML = '<a href="alpaca://video/video-1">Demo</a>';

      chatDisplay._hydrateInlineVideoRefs(segment, 0);
      await chatDisplay.gatedToolResultLoads.get("0:video-1");

      expect(chatDisplay.answerToolResults.get(0).get("video-1")).toBe(
        fullResult,
      );
      expect(window.pythonAPI.get_gated_tool_output).toHaveBeenCalledTimes(1);
    });

    it("does not resolve image references across answers", () => {
      const result =
        "@@ALPACA_IMAGE_RESULT@@image/png@@ALPACA_FIELD@@QUJDRA==@@ALPACA_FIELD@@Preview";
      chatDisplay.registerToolResult(0, "shot-1", result);

      expect(
        chatDisplay._resolveInlineImageRefs(
          "![Preview](alpaca://image/shot-1)",
          1,
        ),
      ).toBe("![Preview](alpaca://image/shot-1)");
    });

    it("re-renders an already-painted reference when its result arrives", () => {
      chatDisplay.appendToAnswerBuffer(
        0,
        "![Preview](alpaca://image/late-shot)",
        true,
      );
      marked.parse.mockClear();

      chatDisplay.registerToolResult(
        0,
        "late-shot",
        "@@ALPACA_IMAGE_RESULT@@image/jpeg@@ALPACA_FIELD@@QUJDRA==@@ALPACA_FIELD@@Late preview",
      );

      expect(marked.parse).toHaveBeenCalledWith("![Preview](blob:image-1)");
    });

    it("re-renders an already-painted video reference when its result arrives", () => {
      window.VideoResultUtils = {
        parse: jest.fn().mockReturnValue({
          mimeType: "video/webm",
          locator: "demo",
          size: 10,
          description: "demo",
        }),
        load: jest.fn().mockResolvedValue("blob:demo"),
        clear: jest.fn(),
      };
      chatDisplay.appendToAnswerBuffer(
        0,
        "[Demo](alpaca://video/late-video)",
        true,
      );
      const hydrateSpy = jest.spyOn(chatDisplay, "_hydrateInlineVideoRefs");

      chatDisplay.registerToolResult(0, "late-video", "video marker");

      // A re-render was triggered (not just recorded silently) — this is
      // what lets _hydrateInlineVideoRefs see the now-available result and
      // swap the still-rendered <a href="alpaca://video/..."> for a player.
      expect(hydrateSpy).toHaveBeenCalledWith(expect.anything(), 0);
    });

    it("leaves malformed or unsafe image results unresolved", () => {
      chatDisplay.registerToolResult(
        0,
        "unsafe",
        "@@ALPACA_IMAGE_RESULT@@image/svg+xml@@ALPACA_FIELD@@PHN2Zz4=@@ALPACA_FIELD@@Unsafe",
      );

      expect(
        chatDisplay._resolveInlineImageRefs(
          "![Unsafe](alpaca://image/unsafe)",
          0,
        ),
      ).toBe("![Unsafe](alpaca://image/unsafe)");
    });
  });

  describe("clear", () => {
    it("should clear the container and release loaded image URLs", () => {
      chatDisplay.addQuestion("Test");
      chatDisplay.registerToolResult(
        0,
        "shot",
        "@@ALPACA_IMAGE_RESULT@@image/png@@ALPACA_FIELD@@QUJDRA==@@ALPACA_FIELD@@Preview",
      );
      chatDisplay._resolveInlineImageRefs("![Preview](alpaca://image/shot)", 0);
      chatDisplay.clear();

      expect(container.innerHTML).toBe("");
      expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:image-1");
    });

    it("should clear answer buffers", () => {
      chatDisplay.appendToAnswerBuffer(0, "Hello", false);
      chatDisplay.clear();

      expect(chatDisplay.answerBuffers.size).toBe(0);
    });

    it("should clear pending folds", () => {
      chatDisplay.pendingFolds.set("test-key", { content: "test" });
      chatDisplay.clear();

      expect(chatDisplay.pendingFolds.size).toBe(0);
    });

    it("should clear injected folds", () => {
      chatDisplay.injectedFolds.set("test-key", { content: "test" });
      chatDisplay.clear();

      expect(chatDisplay.injectedFolds.size).toBe(0);
    });

    it("should reset current answer index", () => {
      chatDisplay.appendContent({
        type: "content",
        content: "Hello",
        answer_index: 5,
      });
      chatDisplay.clear();

      expect(chatDisplay.currentAnswerIndex).toBe(-1);
    });
  });

  describe("scrollToBottom", () => {
    it("should set scrollTop to scrollHeight", () => {
      // Mock scrollHeight since JSDOM doesn't fully support it
      Object.defineProperty(container, "scrollHeight", {
        value: 1000,
        writable: true,
      });

      chatDisplay.scrollToBottom();

      expect(container.scrollTop).toBe(1000);
    });
  });

  describe("setStreaming", () => {
    it("should set streaming state", () => {
      chatDisplay.setStreaming(true);

      expect(chatDisplay.isStreaming).toBe(true);
    });

    it("should clear streaming state", () => {
      chatDisplay.setStreaming(true);
      chatDisplay.setStreaming(false);

      expect(chatDisplay.isStreaming).toBe(false);
    });
  });

  describe("replaceProgressLine", () => {
    it("should create progress indicator", () => {
      chatDisplay.replaceProgressLine("Loading...", 0);

      const progress = container.querySelector(".progress-indicator");
      expect(progress).not.toBeNull();
    });

    it("should set progress content", () => {
      chatDisplay.replaceProgressLine("Loading...", 0);

      const progress = container.querySelector(".progress-indicator");
      expect(progress.textContent).toBe("Loading...");
    });

    it("should update existing progress indicator", () => {
      chatDisplay.replaceProgressLine("Loading...", 0);
      chatDisplay.replaceProgressLine("Still loading...", 0);

      const progress = container.querySelectorAll(".progress-indicator");
      expect(progress.length).toBe(1);
      expect(progress[0].textContent).toBe("Still loading...");
    });

    it("should remove progress indicator when content is empty", () => {
      chatDisplay.replaceProgressLine("Loading...", 0);
      chatDisplay.replaceProgressLine("", 0);

      const progress = container.querySelector(".progress-indicator");
      expect(progress).toBeNull();
    });
  });

  describe("showError", () => {
    it("should create error element", () => {
      chatDisplay.showError("Something went wrong", 0);

      const error = container.querySelector(".error-message");
      expect(error).not.toBeNull();
    });

    it("should set error message", () => {
      chatDisplay.showError("Something went wrong", 0);

      const error = container.querySelector(".error-message");
      expect(error.textContent).toBe("Something went wrong");
    });

    it("should apply error styling", () => {
      chatDisplay.showError("Something went wrong", 0);

      const error = container.querySelector(".error-message");
      expect(error.style.color).toContain("var(--error-color)");
    });
  });

  describe("storeFoldData", () => {
    it("should store fold in pendingFolds", () => {
      chatDisplay.storeFoldData(0, "Tool call content", "call", "tool-1");

      expect(chatDisplay.pendingFolds.size).toBeGreaterThan(0);
    });

    it("should generate deterministic fold ID", () => {
      chatDisplay.storeFoldData(0, "Tool call content", "call", "tool-1");

      const foldData = Array.from(chatDisplay.pendingFolds.values())[0];
      expect(foldData.id).toMatch(/^fold-call-0-/);
    });

    it("should avoid duplicates for same content", () => {
      chatDisplay.storeFoldData(0, "Same content", "call", "tool-1");
      chatDisplay.storeFoldData(0, "Same content", "call", "tool-1");

      expect(chatDisplay.pendingFolds.size).toBe(1);
    });

    it("should add placeholder to buffer if exists", () => {
      chatDisplay.appendToAnswerBuffer(0, "Hello", false);
      chatDisplay.storeFoldData(0, "Tool call", "call", "tool-1");

      const bufferData = chatDisplay.answerBuffers.get(0);
      expect(bufferData.buffer).toContain("FOLD_PLACEHOLDER");
    });
  });

  describe("setPreFoldsText", () => {
    it("should create buffer with text", () => {
      chatDisplay.setPreFoldsText(0, "Pre-fold text");

      expect(chatDisplay.answerBuffers.has(0)).toBe(true);
    });

    it("should not create buffer for empty text", () => {
      chatDisplay.setPreFoldsText(0, "");

      expect(chatDisplay.answerBuffers.has(0)).toBe(false);
    });
  });

  describe("_isNaturalBreakPoint", () => {
    it("should return true for double newline", () => {
      expect(chatDisplay._isNaturalBreakPoint("Hello\n\n")).toBe(true);
    });

    it("should return true for code fence", () => {
      expect(chatDisplay._isNaturalBreakPoint("Hello\n```")).toBe(true);
    });

    it("should return true for period space", () => {
      expect(chatDisplay._isNaturalBreakPoint("Hello. ")).toBe(true);
    });

    it("should return true for question space", () => {
      expect(chatDisplay._isNaturalBreakPoint("Hello? ")).toBe(true);
    });

    it("should return true for exclamation space", () => {
      expect(chatDisplay._isNaturalBreakPoint("Hello! ")).toBe(true);
    });

    it("should return false for other endings", () => {
      expect(chatDisplay._isNaturalBreakPoint("Hello")).toBe(false);
    });
  });

  describe("_closeOpenFences", () => {
    it("should close open code fences", () => {
      const result = chatDisplay._closeOpenFences("```javascript\ncode");

      expect(result).toContain("```");
      expect(result.endsWith("```")).toBe(true);
    });

    it("should handle multiple open fences", () => {
      const result = chatDisplay._closeOpenFences("```\n```javascript\ncode");

      expect(result).toContain("```");
    });

    it("should not modify closed fences", () => {
      const input = "```javascript\ncode\n```";
      const result = chatDisplay._closeOpenFences(input);

      expect(result).toBe(input);
    });
  });

  describe("_simpleHash", () => {
    it("should return consistent hash for same string", () => {
      const hash1 = chatDisplay._simpleHash("test");
      const hash2 = chatDisplay._simpleHash("test");

      expect(hash1).toBe(hash2);
    });

    it("should return different hashes for different strings", () => {
      const hash1 = chatDisplay._simpleHash("test1");
      const hash2 = chatDisplay._simpleHash("test2");

      expect(hash1).not.toBe(hash2);
    });

    it("should return positive hash", () => {
      const hash = chatDisplay._simpleHash("test");

      // Hash is base-36 string; verify it contains only valid base-36 chars (0-9, a-z)
      expect(hash).toMatch(/^[0-9a-z]+$/);
      // Verify it's a valid base-36 number (not negative, not empty)
      expect(parseInt(hash, 36)).toBeGreaterThanOrEqual(0);
    });
  });

  describe("completion packet", () => {
    it("groups screenshots, video, tests, and diffs as reviewable evidence", () => {
      chatDisplay.appendToAnswerBuffer(0, "Task complete", true);
      const wrapper = chatDisplay.answerBuffers.get(0).answerWrapper;
      window.ImageResultUtils.parse = jest.fn((body) =>
        body === "screenshot" ? { mimeType: "image/png" } : null,
      );
      window.VideoResultUtils = {
        parse: jest.fn((body) =>
          body === "video" ? { mimeType: "video/mp4" } : null,
        ),
      };

      const addPair = (id, callBody, resultBody) => {
        const call = document.createElement("tool-fold");
        call.id = `fold-call-0-${id}`;
        call.setAttribute("data-type", "call");
        call.getBody = () => callBody;
        const result = document.createElement("tool-fold");
        result.id = `fold-result-0-${id}`;
        result.setAttribute("data-type", "result");
        result.getBody = () => resultBody;
        wrapper.append(call, result);
      };
      addPair("image", "view image", "screenshot");
      addPair("video", "record demo", "video");
      addPair("tests", '{"command":"npm test"}', "12 tests passed");
      addPair("diff", '{"command":"git diff"}', "diff --git a/a b/a");

      chatDisplay._renderCompletionPacket(0);

      const packet = wrapper.querySelector(".completion-packet");
      expect(packet).not.toBeNull();
      expect(packet.textContent).toContain("Completion packet");
      expect(packet.textContent).toContain("Screenshots");
      expect(packet.textContent).toContain("Video");
      expect(packet.textContent).toContain("Tests");
      expect(packet.textContent).toContain("Diffs");
    });
  });
});
