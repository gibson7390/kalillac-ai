/* ==========================================================================
   Kalillac AI — native chat frontend (vanilla JS)
   - Same-origin POST /api/chat
   - session_id lives ONLY in a page-memory variable. This script never reads
     or writes localStorage, IndexedDB, cookies, or any persistent store. Its
     only sessionStorage use is the homepage's one-time handoff (below): it
     removes the homepage's envelope -- except one too old for it to take,
     which it leaves, and one it could not show it took, which it puts back
     unchanged -- and keeps a bounded list of recently used random
     identifiers, never a message of its own.
   - Model output is parsed by the locally vendored marked, then sanitized by
     the locally vendored DOMPurify BEFORE it touches innerHTML. Fenced code
     with a known language label is then syntax-highlighted from its text by
     the locally vendored highlight.js (re-sanitized to plain token spans).
   - No analytics, no tracking, no remote fonts, no CDN.
   ========================================================================== */
(function () {
  "use strict";

  // ---- page-memory session state (destroyed on reload) --------------------
  var SESSION_ID = null;          // opaque token from the server; RAM only
  var inFlight = false;
  var controller = null;          // AbortController for the active request

  /* TURNS is the single source of truth for conversation history.
     Each entry: { user: string, assistant: string, row: HTMLElement }
     Only COMPLETED exchanges live here. The API payload is derived from it, so
     the current message is never duplicated and Retry cannot desynchronize
     what the UI shows from what the backend receives. */
  var TURNS = [];

  /* The one exchange whose send did not complete (failed or stopped), or null.
     { text, history, userRow, shell, draftRevision, outcome }. It never enters
     TURNS; it stays on screen until it is retried, a new message is sent, or
     the conversation is reset. */
  var failedExchange = null;

  /* Bumped by every user edit of the composer (typing, paste, cut, a starter
     chip). Programmatic clears and restores do not bump it, so a submitted
     message is restored only while the composer is still the one its send
     emptied. */
  var draftRevision = 0;

  /* Bumped by End & erase. A request started before it belongs to the erased
     conversation: when it settles, nothing it carries is shown, kept or
     restored, and it no longer owns the Send/Stop control. */
  var conversationEpoch = 0;

  /* End & erase requests, per opaque session id: { attempt, state } where
     state is "pending", "removed", "not_found" or "failed". Only an id's
     latest attempt may record its result. The map holds just the ids of the
     current erase round and empties once every one is confirmed, so it never
     accumulates. Never any content. */
  var eraseAttempts = {};
  var eraseAttemptSeq = 0;

  var conversation = document.getElementById("conversation");
  var thread = document.getElementById("thread");
  var emptyState = document.getElementById("empty");
  var form = document.getElementById("composer");
  var input = document.getElementById("composer-input");
  var actionBtn = document.getElementById("send-btn");

  // Logo fallback: the logo is shown from the first frame (its size is
  // reserved, so nothing shifts) and only a failed load swaps in the wordmark,
  // never a broken-image icon. Also handle cached load/error events that may
  // have completed before app.js attached its listeners.
  var logo = document.getElementById("brand-logo");
  var brand = logo && logo.parentNode;

  function syncLogoState() {
    if (!logo) return;
    var failed = logo.complete && logo.naturalWidth === 0;
    logo.hidden = failed;
    if (brand && brand.classList) {
      brand.classList.toggle("has-logo", !failed);
    }
  }

  if (logo) {
    logo.addEventListener("load", syncLogoState);
    logo.addEventListener("error", syncLogoState);
    syncLogoState();
  }

  // ---- Markdown configuration ---------------------------------------------
  if (window.marked && typeof window.marked.setOptions === "function") {
    window.marked.setOptions({
      gfm: true,
      breaks: false,
      headerIds: false,
      mangle: false
    });
  }

  // DOMPurify config: allow only presentational markup. Event handlers, style,
  // and dangerous URI schemes are all stripped.
  var PURIFY_CONFIG = {
    ALLOWED_TAGS: [
      "p", "br", "hr", "strong", "em", "del", "code", "pre",
      "h1", "h2", "h3", "h4", "h5", "h6",
      "ul", "ol", "li", "blockquote",
      "a", "table", "thead", "tbody", "tr", "th", "td", "span"
    ],
    ALLOWED_ATTR: ["href", "title", "class"],
    ALLOW_DATA_ATTR: false,
    ALLOWED_URI_REGEXP: /^(?:(?:https?|mailto):|[^a-z]|[a-z+.\-]+(?:[^a-z+.\-:]|$))/i,
    FORBID_TAGS: ["script", "style", "iframe", "object", "embed", "form", "input"],
    FORBID_ATTR: ["style", "onerror", "onload", "onclick", "onmouseover"]
  };

  function escapeHtml(s) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;")
            .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  /*
   * Preserve supported LaTeX delimiters before Marked sees them.
   *
   * Marked treats \(, \), \[ and \] as Markdown escapes. Without this
   * protection a valid model response such as
   *
   *   \(\lim_{x\to4} f(x)=-2\)
   *
   * reaches the browser as visible LaTeX instead of mathematics.
   *
   * We intentionally support:
   *   \( ... \)    inline math
   *   \[ ... \]    display math
   *   $$ ... $$    display math
   *
   * Single-dollar $...$ math is deliberately NOT enabled because ordinary
   * currency such as "$20 to $30" must remain ordinary text.
   */
  function makeMathPlaceholderPrefix() {
    var suffix = "";

    if (
      window.crypto &&
      typeof window.crypto.getRandomValues === "function"
    ) {
      var words = new Uint32Array(4);
      window.crypto.getRandomValues(words);

      for (var i = 0; i < words.length; i++) {
        suffix += words[i].toString(16).padStart(8, "0");
      }
    } else {
      // Collision-avoidance fallback only. This value is not a credential,
      // session identifier, or security boundary.
      suffix =
        Date.now().toString(36) +
        Math.random().toString(36).slice(2);
    }

    return "KALILLACMATH" + suffix + "P";
  }

  function protectMathForMarkdown(text) {
    var source = String(text == null ? "" : text);
    var items = [];
    var prefix = makeMathPlaceholderPrefix();

    function stash(match) {
      var token =
        prefix +
        String(items.length) +
        "END";

      items.push(match);
      return token;
    }

    // Match math only outside code, including multi-backtick spans and
    // tilde fences. Never pair delimiters across an actual code block.
    source = mapOutsideCode(source, function (part) {
      part = part.replace(/\\\[[\s\S]*?\\\]/g, stash);
      part = part.replace(/\$\$[\s\S]*?\$\$/g, stash);
      part = part.replace(/\\\([\s\S]*?\\\)/g, stash);
      return protectUnfinishedMath(part, stash, prefix);
    });

    return {
      text: source,
      items: items,
      prefix: prefix
    };
  }

  /*
   * A reply cut off inside mathematics ends with an opening delimiter that
   * has no closer, and the continuation can begin with a closer that has no
   * opener. After complete pairs are protected, keep such a fragment as
   * literal text: Marked would otherwise drop its backslashes, and it is
   * never closed or completed here. Fenced and inline code are left alone.
   */
  function mapOutsideCode(source, transform) {
    function mapped(part) {
      // A placeholder must not consume the line break that introduces the
      // next code fence, or Markdown would stop recognizing that fence.
      var suffix = /\n+$/.exec(part);
      var end = suffix ? part.length - suffix[0].length : part.length;
      return transform(part.slice(0, end)) + part.slice(end);
    }
    var boundaries = /^[ \t]*(`{3,}|~{3,})[^\n]*(?:\n|$)|(`+)/gm;
    var result = "";
    var last = 0;
    var match;
    while ((match = boundaries.exec(source)) !== null) {
      var marker = match[1] || match[2];
      var end;
      if (match[1]) {
        var closeFence = new RegExp("^[ \\t]*" + marker[0] + "{" + marker.length + ",}[ \\t]*(?:\\n|$)", "gm");
        closeFence.lastIndex = boundaries.lastIndex;
        var close = closeFence.exec(source);
        end = close ? closeFence.lastIndex : source.length;
      } else {
        var closeSpan = new RegExp("(^|[^`])`{" + marker.length + "}(?!`)", "g");
        closeSpan.lastIndex = boundaries.lastIndex;
        var span = closeSpan.exec(source);
        if (!span) continue;
        end = closeSpan.lastIndex;
      }
      result += mapped(source.slice(last, match.index)) + source.slice(match.index, end);
      last = end;
      boundaries.lastIndex = end;
    }
    return result + mapped(source.slice(last));
  }

  function protectUnfinishedMath(source, stash, prefix) {
    // Complete expressions already have placeholders. Leave an unmatched
    // opener literal, without manufacturing a closer or missing content.
    var opener = source.search(/\\\[|\\\(|\$\$/);
    if (opener !== -1) {
      var tail = source.slice(opener);
      var nextMath = tail.indexOf(prefix);
      var end = nextMath === -1 ? source.length : opener + nextMath;
      source = source.slice(0, opener) + stash(source.slice(opener, end)) + source.slice(end);
    }
    // Preserve a leading orphan fragment, without consuming completed math.
    var closer = /\\\]|\\\)/.exec(source);
    if (closer) {
      var head = source.slice(0, closer.index + closer[0].length);
      if (head.indexOf(prefix) === -1) {
        source = stash(head) + source.slice(head.length);
      } else {
        source = source.slice(0, closer.index) + stash(closer[0]) + source.slice(closer.index + closer[0].length);
      }
    }
    return source;
  }

  /*
   * Restore protected mathematics as text nodes, never by concatenating
   * unsanitized model output back into an HTML string.
   */
  function restoreMathPlaceholders(container, items, prefix) {
    if (!container || !items || !items.length || !prefix) return;

    var walker = document.createTreeWalker(
      container,
      NodeFilter.SHOW_TEXT
    );

    var nodes = [];
    while (walker.nextNode()) {
      nodes.push(walker.currentNode);
    }

    var escapedPrefix = prefix.replace(
      /[.*+?^${}()|[\]\\]/g,
      "\\$&"
    );

    var tokenPattern = new RegExp(
      escapedPrefix + "(\\d+)END",
      "g"
    );

    for (var i = 0; i < nodes.length; i++) {
      var node = nodes[i];
      var value = node.nodeValue || "";

      tokenPattern.lastIndex = 0;

      if (!tokenPattern.test(value)) continue;

      tokenPattern.lastIndex = 0;

      var fragment = document.createDocumentFragment();
      var lastIndex = 0;
      var match;

      while ((match = tokenPattern.exec(value)) !== null) {
        if (match.index > lastIndex) {
          fragment.appendChild(
            document.createTextNode(
              value.slice(lastIndex, match.index)
            )
          );
        }

        var itemIndex = Number(match[1]);

        fragment.appendChild(
          document.createTextNode(
            itemIndex >= 0 && itemIndex < items.length
              ? items[itemIndex]
              : match[0]
          )
        );

        lastIndex = tokenPattern.lastIndex;
      }

      if (lastIndex < value.length) {
        fragment.appendChild(
          document.createTextNode(value.slice(lastIndex))
        );
      }

      if (node.parentNode) {
        node.parentNode.replaceChild(fragment, node);
      }
    }
  }

  /*
   * KaTeX operates only after Markdown HTML has passed through DOMPurify.
   * trust:false is explicit: model text is never trusted to enable KaTeX
   * commands that can inject arbitrary HTML, attributes, URLs, or resources.
   *
   * pre/code are ignored so literal LaTeX inside code examples stays literal.
   * The server's source list (presentSourceList) is ignored too: its titles
   * are literal search-result text, never mathematics.
   */
  function renderMathSafe(container) {
    if (
      !container ||
      typeof window.renderMathInElement !== "function"
    ) {
      return;
    }

    try {
      window.renderMathInElement(container, {
        delimiters: [
          { left: "\\[", right: "\\]", display: true },
          { left: "$$", right: "$$", display: true },
          { left: "\\(", right: "\\)", display: false }
        ],
        ignoredTags: [
          "script",
          "noscript",
          "style",
          "textarea",
          "pre",
          "code",
          "option"
        ],
        ignoredClasses: ["source-list"],
        throwOnError: false,
        trust: false,
        strict: "warn"
      });
    } catch (e) {
      // Rendering failure must never destroy the assistant answer.
      // The original LaTeX remains visible as ordinary text.
    }
  }

  function renderMarkdownSafe(text) {
    var rawHtml;
    try {
      rawHtml = window.marked.parse(String(text == null ? "" : text));
    } catch (e) {
      rawHtml = escapeHtml(String(text == null ? "" : text));
    }
    return window.DOMPurify.sanitize(rawHtml, PURIFY_CONFIG);
  }

  // Wrap every table in a horizontal-scroll container so wide tables scroll
  // inside their own box instead of widening the page.
  function wrapTables(container) {
    var tables = container.querySelectorAll("table");
    for (var i = 0; i < tables.length; i++) {
      var t = tables[i];
      if (t.parentNode && t.parentNode.classList &&
          t.parentNode.classList.contains("table-wrap")) continue;
      var wrap = document.createElement("div");
      wrap.className = "table-wrap";
      t.parentNode.insertBefore(wrap, t);
      wrap.appendChild(t);
    }
  }

  function hardenLinks(container) {
    var links = container.querySelectorAll("a[href]");
    for (var i = 0; i < links.length; i++) {
      links[i].setAttribute("target", "_blank");
      links[i].setAttribute("rel", "noopener noreferrer");
    }
  }

  /* ---- the server's source list: presentation only ------------------------
     After a web search the server appends one list as the reply's last two
     blocks: a paragraph that is exactly **Sources** or **Search results**,
     then a bullet list with one link per entry (source_footer in
     candidate/kalillac_routing/source_trust.py). The server alone decides
     which results are listed, validates every address and limits every link
     in the answer to that list; titles arrive as literal text.

     Markdown alone cannot show who wrote a list: a model can write the same
     shape. So the server also reports the footer it appended, outside the
     reply text, as the response's source_list: { kind: "sources" |
     "search_results", count: N }, computed by application code and sent only
     while the reply still ends with exactly that footer. Without it, or when
     the displayed list's label or entry count disagrees with it, nothing is
     restyled and the reply keeps its ordinary Markdown presentation.

     This step only restyles that final list, after DOMPurify, and only when
     the sanitized DOM has exactly that shape. It reads each link's sanitized
     href and visible text and builds new nodes with textContent, so no title
     is ever parsed as HTML. It never makes anything a link that was not
     already one, never adds, drops, merges or reorders an entry, and never
     changes an address. Anything else -- including a list that is not the
     last block or an entry with extra text or markup -- is left exactly as
     rendered. Copy and history keep the original reply text. */
  // Footer label -> the server's source_list kind and this page's class suffix.
  var SOURCE_LIST_KINDS = {
    "Sources": { kind: "sources", css: "sources" },
    "Search results": { kind: "search_results", css: "search-results" }
  };
  var SOURCE_LIST_MAX = 100;
  var sourceListCount = 0;

  // The response's source_list, if it is exactly the server's shape; else null.
  function sourceListMeta(data) {
    var meta = data && data.source_list;
    if (!meta || typeof meta !== "object") return null;
    if (meta.kind !== "sources" && meta.kind !== "search_results") return null;
    var count = meta.count;
    if (typeof count !== "number" || Math.floor(count) !== count || count < 1 || count > SOURCE_LIST_MAX) return null;
    return { kind: meta.kind, count: count };
  }

  function onlyWhitespaceText(node) {
    return node.nodeType === 3 && !/\S/.test(node.nodeValue);
  }

  // The hostname a reader recognizes. The browser's own URL parser gives
  // the host exactly as the address bar would (IDNs stay in their ASCII
  // form); only a leading "www." is dropped. Never shortened.
  function sourceHost(href) {
    var parsed;
    try { parsed = new URL(href); } catch (e) { return null; }
    if ((parsed.protocol !== "http:" && parsed.protocol !== "https:") || !parsed.hostname) return null;
    return parsed.hostname.replace(/^www\./i, "");
  }

  function sourceListEntries(list) {
    var entries = [];
    var nodes = list.childNodes;
    for (var i = 0; i < nodes.length; i++) {
      var node = nodes[i];
      if (onlyWhitespaceText(node)) continue;
      if (node.nodeType !== 1 || node.tagName !== "LI") return null;
      var link = null;
      for (var j = 0; j < node.childNodes.length; j++) {
        var part = node.childNodes[j];
        if (onlyWhitespaceText(part)) continue;
        if (link || part.nodeType !== 1 || part.tagName !== "A") return null;
        link = part;
      }
      if (!link || link.children.length) return null;
      var href = link.getAttribute("href");
      var title = (link.textContent || "").trim();
      var host = href ? sourceHost(href) : null;
      if (!host || !title) return null;
      entries.push({ href: href, title: title, host: host });
    }
    return entries.length ? entries : null;
  }

  function presentSourceList(container, meta) {
    if (!meta) return;
    var blocks = container.children;
    if (blocks.length < 2) return;
    var heading = blocks[blocks.length - 2];
    var list = blocks[blocks.length - 1];
    if (heading.tagName !== "P" || list.tagName !== "UL") return;
    if (heading.childNodes.length !== 1) return;
    var strong = heading.firstChild;
    if (strong.nodeType !== 1 || strong.tagName !== "STRONG" || strong.children.length) return;
    var label = strong.textContent;
    if (!Object.prototype.hasOwnProperty.call(SOURCE_LIST_KINDS, label)) return;
    if (SOURCE_LIST_KINDS[label].kind !== meta.kind) return;
    var entries = sourceListEntries(list);
    if (!entries || entries.length !== meta.count) return;

    sourceListCount += 1;
    var labelId = "source-list-label-" + sourceListCount;
    var kind = SOURCE_LIST_KINDS[label].css;

    var wrap = document.createElement("div");
    wrap.className = "source-list source-list-" + kind;
    wrap.setAttribute("data-source-kind", kind);

    var caption = document.createElement("p");
    caption.className = "source-list-label";
    caption.id = labelId;
    caption.textContent = label;
    wrap.appendChild(caption);

    var items = document.createElement("ul");
    items.className = "source-list-items";
    items.setAttribute("aria-labelledby", labelId);

    for (var i = 0; i < entries.length; i++) {
      var item = document.createElement("li");
      item.className = "source-item";
      var link = document.createElement("a");
      link.className = "source-link";
      link.setAttribute("href", entries[i].href);
      link.setAttribute("target", "_blank");
      link.setAttribute("rel", "noopener noreferrer");

      var title = document.createElement("span");
      title.className = "source-title";
      title.textContent = entries[i].title;
      var host = document.createElement("span");
      host.className = "source-host";
      host.textContent = entries[i].host;
      var hint = document.createElement("span");
      hint.className = "sr-only";
      hint.textContent = " (opens in a new tab)";

      link.appendChild(title);
      link.appendChild(host);
      link.appendChild(hint);
      item.appendChild(link);
      items.appendChild(item);
    }
    wrap.appendChild(items);

    container.replaceChild(wrap, list);
    container.removeChild(heading);
  }

  // ---- icons ---------------------------------------------------------------
  var ICON_COPY =
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<rect x="9" y="9" width="12" height="12" rx="2"/>' +
    '<path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';

  var ICON_CHECK =
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M20 6L9 17l-5-5"/></svg>';

  var ICON_RETRY =
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v5h5"/></svg>';

  var ICON_NEW =
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M12 5v14"/><path d="M5 12h14"/></svg>';

  // ---- DOM builders --------------------------------------------------------
  /* The empty-state node is detached, not discarded, so a new conversation
     can show it again with its starter chips still wired. */
  function hideEmptyState() {
    if (emptyState && emptyState.parentNode) {
      emptyState.parentNode.removeChild(emptyState);
    }
    conversation.classList.remove("is-empty");
    placeStarter();
  }

  function showEmptyState() {
    if (emptyState && !emptyState.parentNode) {
      if (typeof loadGreeting === "function") { forgetGreeting(); loadGreeting(); }
      thread.appendChild(emptyState);
    }
    conversation.classList.add("is-empty");
    placeStarter();
  }

  /* The example prompts belong to the empty state. They sit in the dock after
     the composer, so the DOM -- and with it the keyboard and screen-reader
     order -- is heading, composer, then the examples, exactly as they appear.
     Once a conversation starts they are detached. */
  var starter = document.getElementById("starter");
  var starterDock = document.getElementById("starter-dock");

  function placeStarter() {
    if (!starter || !emptyState) return;
    var home = starterDock || emptyState;
    if (!emptyState.parentNode) {
      if (starter.parentNode) starter.parentNode.removeChild(starter);
    } else if (starter.parentNode !== home) {
      home.appendChild(starter);
    }
  }

  function addUserMessage(text) {
    hideEmptyState();
    var row = document.createElement("div");
    row.className = "msg msg-user";

    var bubble = document.createElement("div");
    bubble.className = "bubble";
    // User text is NEVER rendered as HTML.
    bubble.style.whiteSpace = "pre-wrap";
    bubble.style.overflowWrap = "anywhere";
    bubble.textContent = text;

    row.appendChild(bubble);
    thread.appendChild(row);
    scrollToBottom();
    return row;
  }

  function addAssistantShell() {
    hideEmptyState();
    var row = document.createElement("div");
    row.className = "msg msg-assistant";

    var bubble = document.createElement("div");
    bubble.className = "bubble";

    var roleLabel = document.createElement("div");
    roleLabel.className = "msg-role";
    roleLabel.textContent = "Kalillac";
    bubble.appendChild(roleLabel);

    var body = document.createElement("div");
    body.className = "md";
    bubble.appendChild(body);

    row.appendChild(bubble);
    thread.appendChild(row);
    scrollToBottom();
    return { row: row, bubble: bubble, body: body };
  }

  function setThinking(shell) {
    shell.body.innerHTML =
      '<div class="thinking"><span>Kalillac is thinking</span>' +
      '<span class="dots"><span></span><span></span><span></span></span></div>';
    scrollToBottom();
  }

  function renderAssistantText(shell, text, sourceList) {
    var protectedMath = protectMathForMarkdown(text);

    // Markdown-generated HTML is sanitized before entering the DOM.
    shell.body.innerHTML = renderMarkdownSafe(protectedMath.text);

    // Restore only text, never unsanitized HTML, then let trusted local KaTeX
    // render supported mathematics.
    restoreMathPlaceholders(
      shell.body,
      protectedMath.items,
      protectedMath.prefix
    );
    // Before KaTeX, which skips the presented list: titles stay literal text.
    presentSourceList(shell.body, sourceList);
    renderMathSafe(shell.body);

    wrapTables(shell.body);
    hardenLinks(shell.body);
    highlightCode(shell.body);
    addCodeCopy(shell.body);
  }

  /* Each fenced block gets its own header: the language the fence named (if
     any) and a Copy control for that block alone. It copies the block's text
     content exactly as the reply carried it, without the final line break;
     highlighting never changes that text. The header is built with
     createElement and textContent, so nothing from the reply is parsed as
     HTML here. Inline code gets no control, and the answer's own Copy still
     copies the whole stored reply. */
  var CODE_LABEL_MAX = 24;

  function addCodeCopy(container) {
    if (!container) return;
    var blocks = container.querySelectorAll("pre > code");
    for (var i = 0; i < blocks.length; i++) {
      var code = blocks[i];
      var pre = code.parentNode;
      var parent = pre.parentNode;
      if (!parent || (parent.classList && parent.classList.contains("code-block"))) continue;

      var wrap = document.createElement("div");
      wrap.className = "code-block";
      var bar = document.createElement("div");
      bar.className = "code-bar";

      var match = CODE_LANGUAGE_RE.exec(code.className || "");
      var label = document.createElement("span");
      label.className = "code-lang";
      label.textContent = match ? match[1].slice(0, CODE_LABEL_MAX) : "";

      var button = document.createElement("button");
      button.type = "button";
      button.className = "code-copy";
      button.setAttribute("aria-label", match ? "Copy " + label.textContent + " code" : "Copy code");
      button.innerHTML = ICON_COPY + "<span>Copy</span>";
      button.addEventListener("click", copyCodeHandler(code, button));

      bar.appendChild(label);
      bar.appendChild(button);
      parent.insertBefore(wrap, pre);
      wrap.appendChild(bar);
      wrap.appendChild(pre);
    }
  }

  function copyCodeHandler(code, button) {
    return function () {
      copyText((code.textContent || "").replace(/\n$/, ""), button);
    };
  }

  /* Syntax highlighting for fenced code, presentation only. It runs on the
     already-sanitized DOM and starts from each block's text content, never
     its markup, so model text is never parsed as HTML. highlight.js escapes
     that text into token spans; the result is sanitized again to spans with
     class attributes only, and kept only if its text equals the original
     exactly. Unlabeled fences, unknown labels and inline code stay plain.
     Copy uses the stored reply text, so token markup is never copied. */
  var CODE_LANGUAGE_RE = /(?:^|\s)language-([\w#+.-]+)(?:\s|$)/;
  var HIGHLIGHT_PURIFY_CONFIG = {
    ALLOWED_TAGS: ["span"],
    ALLOWED_ATTR: ["class"],
    ALLOW_DATA_ATTR: false
  };

  function highlightCode(container) {
    var hljs = window.hljs;
    if (!container || !hljs || typeof hljs.highlight !== "function" ||
        typeof hljs.getLanguage !== "function" || !window.DOMPurify) {
      return;
    }

    var blocks = container.querySelectorAll("pre > code");
    for (var i = 0; i < blocks.length; i++) {
      var code = blocks[i];
      var match = CODE_LANGUAGE_RE.exec(code.className || "");
      if (!match || !hljs.getLanguage(match[1])) continue;

      var source = code.textContent;
      try {
        var tokens = hljs.highlight(source, { language: match[1], ignoreIllegals: true }).value;
        code.innerHTML = window.DOMPurify.sanitize(tokens, HIGHLIGHT_PURIFY_CONFIG);
        if (code.textContent === source) {
          code.classList.add("hljs");
        } else {
          code.textContent = source;
        }
      } catch (e) {
        code.textContent = source;
      }
    }
  }

  function showNote(shell, message, kind) {
    shell.body.innerHTML = "";
    var note = document.createElement("div");
    note.className = kind === "error" ? "error-note" : "notice-note";
    note.textContent = message;
    shell.body.appendChild(note);
    scrollToBottom();
  }

  /* Copy + Retry live under a COMPLETED assistant answer only. They are added
     after the reply lands, never on a thinking or error row. */
  function addActions(shell, turnIndex) {
    var bar = document.createElement("div");
    bar.className = "msg-actions";

    var copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "msg-action";
    copyBtn.setAttribute("aria-label", "Copy response");
    copyBtn.innerHTML = ICON_COPY + "<span>Copy</span>";
    copyBtn.addEventListener("click", function () {
      copyText(TURNS[turnIndex] ? TURNS[turnIndex].assistant : "", copyBtn);
    });

    var retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "msg-action";
    retryBtn.setAttribute("aria-label", "Retry this response");
    retryBtn.innerHTML = ICON_RETRY + "<span>Retry</span>";
    retryBtn.addEventListener("click", function () { retryTurn(turnIndex); });

    bar.appendChild(copyBtn);
    // A saved Space answer is already stored: regenerating it here would leave the screen and the
    // saved conversation different, so it has Copy only.
    if (!SPACE) bar.appendChild(retryBtn);
    shell.row.appendChild(bar);
    return bar;
  }

  function clearActions(shell) {
    var bars = shell.row.querySelectorAll(".msg-actions");
    for (var i = 0; i < bars.length; i++) {
      bars[i].parentNode.removeChild(bars[i]);
    }
  }

  /* The single action under a failed or stopped exchange: Retry, or New
     conversation when the conversation itself is too long. Always visible,
     since there is no answer to hover over. */
  function addFailureAction(shell, action, onClick) {
    var bar = document.createElement("div");
    bar.className = "msg-actions is-visible";

    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "msg-action";

    if (action === "new-conversation") {
      btn.setAttribute("aria-label", "Start a new conversation");
      btn.innerHTML = ICON_NEW + "<span>New conversation</span>";
    } else {
      btn.setAttribute("aria-label", "Retry this message");
      btn.innerHTML = ICON_RETRY + "<span>Retry</span>";
    }

    btn.addEventListener("click", onClick);
    bar.appendChild(btn);
    shell.row.appendChild(bar);
  }

  /* Clipboard API needs a secure context. Fall back to a temporary textarea +
     execCommand so copy still works over plain http on a LAN/staging host. */
  function copyText(text, btn) {
    function done() {
      var original = btn.innerHTML;
      btn.classList.add("is-done");
      btn.innerHTML = ICON_CHECK + "<span>Copied</span>";
      window.setTimeout(function () {
        btn.classList.remove("is-done");
        btn.innerHTML = original;
      }, 1600);
    }
    function fallback() {
      try {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.left = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
        done();
      } catch (e) { /* clipboard unavailable; fail quietly */ }
    }

    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else {
      fallback();
    }
  }

  // ---- scroll management ---------------------------------------------------
  var stickToBottom = true;

  function atBottom() {
    return conversation.scrollHeight - conversation.scrollTop -
           conversation.clientHeight < 80;
  }

  function scrollToBottom(force) {
    if (!force && !stickToBottom) return;
    window.requestAnimationFrame(function () {
      conversation.scrollTop = conversation.scrollHeight;
    });
  }

  conversation.addEventListener("scroll", function () {
    stickToBottom = atBottom();
  });

  // ---- send authority ------------------------------------------------------
  /* The one source of truth for whether this page may send what is in the
     message box, or clear or replace it. It is withheld only while the box
     holds a homepage message this page could not show it took (see the
     handoff at the end of this file): the homepage may still own that message
     and give it back, so here it stays read-only, for selecting and copying,
     and nothing sends, clears or replaces it. Every request is built by
     requestReply(), and it and every way into it -- send(), which Enter,
     Send and the form all call, retryExchange() and retryTurn() -- refuse
     without authority, as do End & erase and the example prompts. Nothing
     grants it back in this page: no timer, deadline, navigation, cache
     restore or later showing. It is kept on the form itself, so any other
     copy of this script in the document reads the same answer. */
  function hasAuthority() {
    return form.getAttribute("data-authority") !== "withheld";
  }

  // ---- busy / send / stop state -------------------------------------------
  function setBusy(busy) {
    inFlight = busy;
    actionBtn.classList.toggle("is-stop", busy);
    actionBtn.setAttribute("aria-label", busy ? "Stop generating" : "Send message");
    actionBtn.title = busy ? "Stop" : "Send";
    actionBtn.disabled = false;                 // Stop must stay clickable
    if (!busy) syncSendEnabled();
    input.readOnly = busy || !hasAuthority() || accountWithheld();   // readOnly, not disabled, so the
                                                                 // iOS keyboard does not dismiss
    syncEraseEnabled();
  }

  function syncSendEnabled() {
    syncEraseEnabled();
    if (inFlight) return;
    if (!hasAuthority() || accountWithheld()) {
      actionBtn.disabled = true;
      return;
    }
    // A new Space conversation still being created: nothing can be sent until it is confirmed and on screen.
    actionBtn.disabled = limitHeld || creationHolds() || input.value.trim().length === 0;
    if (spaceDestinationGone()) actionBtn.disabled = true;      // A deleted conversation is never a destination.
  }

  // ---- history payload -----------------------------------------------------
  /* Derived from completed TURNS only. The current message is sent separately
     as `message`, so it is never present twice. */
  function buildHistory() {
    var out = [];
    for (var i = 0; i < TURNS.length; i++) {
      out.push({ role: "user", content: TURNS[i].user });
      out.push({ role: "assistant", content: TURNS[i].assistant });
    }
    return out;
  }

  // ---- outcomes --------------------------------------------------------------
  /* Every unsuccessful send ends in exactly one of these fixed outcomes. The
     backend's fixed error code selects it; no other response text is ever
     shown. action: "retry", "new-conversation" or null. */
  var COPY_UNREACHABLE =
    "Kalillac couldn't reach the server. Check your connection and try again.";
  var COPY_INCOMPLETE = "Kalillac couldn't complete the request. Please try again.";
  var COPY_UNREADABLE = "Kalillac couldn't read that request. Please try again.";
  var COPY_BUSY = "Kalillac is busy right now. Please try again in a moment.";
  var COPY_STOPPED = "Stopped.";
  var COPY_DAILY_LIMIT = "You’ve used today’s 10 free responses.";

  var OUTCOME_UNREACHABLE = { message: COPY_UNREACHABLE, kind: "error", action: "retry" };
  var OUTCOME_INCOMPLETE = { message: COPY_INCOMPLETE, kind: "error", action: "retry" };
  var OUTCOME_BUSY = { message: COPY_BUSY, kind: "error", action: "retry" };
  var OUTCOME_STOPPED = { message: COPY_STOPPED, kind: "notice", action: "retry" };
  /* The anonymous daily allowance is used up: a neutral notice, no Retry, and
     the fixed daily-limit dialog. */
  var OUTCOME_DAILY_LIMIT = { message: COPY_DAILY_LIMIT, kind: "notice", action: null, dialog: true };
  /* The conversation's session was ended (End & erase, possibly elsewhere): the
     next message starts a new session. */
  /* A signed-in account's own daily limit (a 429 only). No number is shown: the
     allowances are the deployment's, and the day is the UTC day. */
  var OUTCOME_ACCOUNT_DAILY_LIMIT = {
    message: "You’ve reached today’s message limit for this account. " +
             "It resets at 12:00 AM UTC.",
    kind: "notice", action: null
  };
  /* A signed-in account's daily bound on provider work, successful or not (a 429
     only). No number, as for the message limit. */
  var OUTCOME_ACCOUNT_PROCESSING_LIMIT = {
    message: "You’ve reached today’s processing limit for this account. " +
             "It resets at 12:00 AM UTC.",
    kind: "notice", action: null
  };
  var OUTCOME_SESSION_ENDED = {
    message: "This conversation was ended. Your next message starts a new one.",
    kind: "notice", action: null
  };

  var OUTCOME_FILE_FAILED = {
    message: "Kalillac couldn't finish working on that file. Please try again.", kind: "error", action: "retry"
  };

  var ERROR_OUTCOMES = {
    invalid_json: { message: COPY_UNREADABLE, kind: "error", action: "retry" },
    invalid_body: { message: COPY_UNREADABLE, kind: "error", action: "retry" },
    invalid_request: { message: COPY_UNREADABLE, kind: "error", action: "retry" },
    empty_message: {
      message: "Please type a message.", kind: "error", action: null
    },
    message_too_long: {
      message: "That message is too long. Please shorten it and try again.",
      kind: "error", action: null
    },
    history_too_long: {
      message: "This conversation is too long to continue. " +
               "Start a new conversation to keep going.",
      kind: "error", action: "new-conversation"
    },
    processing_limit_reached: {
      message: "This request needed more processing than Kalillac allows for one " +
               "message. Try simplifying it or splitting it up.",
      kind: "error", action: null
    },
    busy: OUTCOME_BUSY,
    request_cancelled: OUTCOME_STOPPED,
    service_unavailable: {
      message: "Kalillac is temporarily unavailable. Please try again shortly.",
      kind: "error", action: "retry"
    },
    model_provider_unavailable: {
      message: "Kalillac couldn't get an answer from its AI model just now. " +
               "Please try again shortly.",
      kind: "error", action: "retry"
    },
    request_timeout: {
      message: "That took too long and was stopped. Please try again, " +
               "or try a simpler request.",
      kind: "error", action: "retry"
    },
    internal_error: {
      message: "Something went wrong on Kalillac's end. Please try again.",
      kind: "error", action: "retry"
    },
    anonymous_daily_limit_reached: OUTCOME_DAILY_LIMIT,
    daily_limit_reached: OUTCOME_ACCOUNT_DAILY_LIMIT,
    account_processing_limit_reached: OUTCOME_ACCOUNT_PROCESSING_LIMIT,
    session_ended: OUTCOME_SESSION_ENDED,
    // The browser's session is not the account this page shows (another window signed in or out). A current
    // refusal starts the account check instead (accountChanged); this text is for one already overtaken. No Retry.
    account_changed: {
      message: "The account signed in here changed, so this message wasn't sent.", kind: "error", action: null
    },
    // The account itself was refused (V1 account security): no Retry.
    account_unavailable: { message: "This account isn’t available right now.", kind: "error", action: null },
    unsupported_media_type: { message: COPY_UNREADABLE, kind: "error", action: "retry" },
    // A reasoning mode the account's tier may not use (never silently downgraded).
    reasoning_mode_not_allowed: {
      message: "That reasoning mode isn't available for this account.", kind: "error", action: null
    },
    // Files (a files deployment only).
    files_require_premium: { message: "Files are part of Kalillac Premium.", kind: "error", action: null },
    // The cookie's session is not live (signed out, expired or ended elsewhere): chat, files, Spaces.
    not_authenticated: { message: "Sign in to continue.", kind: "error", action: null },
    file_not_found: {
      message: "An attached file is no longer available. Remove it and try again.", kind: "error", action: null
    },
    // Images (an images deployment): more than one message shows, or a stored image that cannot be used.
    too_many_images: { message: "Attach at most 4 images to one message.", kind: "error", action: null },
    image_unavailable: {
      message: "An attached image is no longer available. Remove it and try again.", kind: "error", action: null
    },
    file_assistant_unavailable: OUTCOME_FILE_FAILED,
    // A Space conversation that is still answering, or whose earlier request for a file could not be checked.
    conversation_busy: {
      message: "Kalillac is still working on this conversation. Wait a moment, then try again.",
      kind: "error", action: "retry"
    },
    operation_recovery_unavailable: {
      message: "Kalillac couldn't check on that file just now. Please try again.", kind: "error", action: "retry"
    },
    operation_recovery_blocked: {
      message: "Kalillac couldn't finish that request for a file. Your stored files are unchanged.",
      kind: "error", action: null
    },
    file_generation_failed: OUTCOME_FILE_FAILED,
    model_output_unusable: OUTCOME_FILE_FAILED,
    model_output_incomplete: OUTCOME_FILE_FAILED,
    model_refused: OUTCOME_FILE_FAILED,
    tool_limit_exceeded: OUTCOME_FILE_FAILED
  };

  /* An HTTP response arrived but was not a usable reply. A recognized fixed
     code wins; a bare 429 is busy; anything else could not be completed. */
  function outcomeForResponse(status, data) {
    var code = data && typeof data.error === "string" ? data.error : null;

    // The daily limit is only ever a 429; the same code on any other status
    // is not a usable outcome.
    if ((code === "anonymous_daily_limit_reached" || code === "daily_limit_reached" ||
         code === "account_processing_limit_reached") && status !== 429) {
      code = null;
    }

    if (code && Object.prototype.hasOwnProperty.call(ERROR_OUTCOMES, code)) {
      return ERROR_OUTCOMES[code];
    }

    if (status === 429) return OUTCOME_BUSY;
    return OUTCOME_INCOMPLETE;
  }

  function isAbort(err) {
    return !!err && err.name === "AbortError";
  }

  // ---- daily-limit dialog ----------------------------------------------------
  /* Its copy is fixed markup in index.html; nothing from the response is shown
     in it. The native modal dialog keeps keyboard focus inside itself and makes
     the page behind it inert while open. Got it, Escape (the cancel event) and
     a click on the backdrop all close it through closeLimitDialog(), which
     returns focus to the composer. Without showModal() only the inline thread
     note is shown. */
  var limitDialog = document.getElementById("limit-dialog");
  var limitDialogOk = document.getElementById("limit-dialog-ok");
  var limitNotice = document.getElementById("limit-notice");

  function limitDialogOpen() {
    return !!(limitDialog && limitDialog.open);
  }

  /* Returns whether the modal dialog opened. */
  function openLimitDialog() {
    if (!limitDialog || !limitDialogOk || typeof limitDialog.showModal !== "function") return false;
    try {
      if (!limitDialog.open) limitDialog.showModal();
      limitDialogOk.focus();
      return true;
    } catch (e) {
      // A dialog that cannot open leaves the composer note as the only notice.
      return false;
    }
  }

  function closeLimitDialog() {
    if (limitDialog && limitDialog.open) limitDialog.close();
    showLimitNotice();
    input.focus({ preventScroll: true });
  }

  /* The allowance hold. The server's 429 is the only authority: this page
     never counts responses. After it, sending pauses on this page -- the
     composer stays editable -- until 00:00 UTC, the documented reset of the
     anonymous allowance, read from this device's clock. A wrong clock only
     moves when the pause lifts; the server still decides, and a refusal after
     that simply shows this flow again. A reload also lifts it. */
  var DAY_MS = 86400000;
  var limitHeld = false;
  var limitHoldTimer = null;

  function msUntilUtcReset() {
    return DAY_MS - (Date.now() % DAY_MS) + 1000;
  }

  function holdForDailyLimit() {
    limitHeld = true;
    if (limitHoldTimer !== null) clearTimeout(limitHoldTimer);
    limitHoldTimer = setTimeout(releaseDailyLimit, msUntilUtcReset());
    actionBtn.setAttribute("aria-describedby", "limit-notice");
    syncSendEnabled();
  }

  function releaseDailyLimit() {
    limitHeld = false;
    limitHoldTimer = null;
    if (limitNotice) limitNotice.hidden = true;
    actionBtn.removeAttribute("aria-describedby");
    syncSendEnabled();
  }

  function showLimitNotice() {
    if (limitNotice && limitHeld) limitNotice.hidden = false;
  }

  /* A refused prompt was never sent as a turn: its optimistic rows are
     removed (the empty state returns if nothing else is on screen), its text
     goes back into the composer, and one dialog explains why. */
  function rejectForDailyLimit(exchange) {
    var rows = [exchange.userRow, exchange.shell.row];
    for (var i = 0; i < rows.length; i++) {
      if (rows[i] && rows[i].parentNode) rows[i].parentNode.removeChild(rows[i]);
    }
    if (failedExchange === exchange) failedExchange = null;
    if (!thread.querySelector(".msg")) showEmptyState();

    restoreDraft(exchange);
    holdForDailyLimit();
    if (!openLimitDialog()) showLimitNotice();
  }

  /* After a send settles, the composer takes focus again unless the
     daily-limit dialog holds it. */
  function focusComposer() {
    if (!inFlight && !limitDialogOpen()) input.focus({ preventScroll: true });
  }

  if (limitDialog && limitDialogOk) {
    limitDialogOk.addEventListener("click", closeLimitDialog);
    limitDialog.addEventListener("cancel", function (event) {
      event.preventDefault();
      closeLimitDialog();
    });
    // The panel fills the dialog box, so only a backdrop click targets the
    // dialog element itself.
    limitDialog.addEventListener("click", function (event) {
      if (event.target === limitDialog) closeLimitDialog();
    });
  }

  function parseJson(body) {
    try { return JSON.parse(body); } catch (e) { return null; }
  }

  // ---- composer ownership -----------------------------------------------------
  /* Put an unsuccessful exchange's text back in the composer only while the
     composer is still the empty one its send left behind. Newer text is never
     overwritten. */
  function restoreDraft(exchange) {
    if (input.value !== "" || draftRevision !== exchange.draftRevision) return;
    input.value = exchange.text;
    autoGrow();
    syncSendEnabled();
  }

  /* A Retry takes its own restored text back out of the composer, but only if
     the user has not changed it since it was restored. */
  function reclaimDraft(exchange) {
    if (input.value !== exchange.text || draftRevision !== exchange.draftRevision) return;
    input.value = "";
    autoGrow();
    syncSendEnabled();
  }

  // ---- core request --------------------------------------------------------
  /* One exchange: the submitted text, the completed-history snapshot taken
     before it was sent, its user row and its assistant shell. Retrying it
     reuses all four. */
  function newExchange(text, history, userRow, shell) {
    return {
      text: text,
      history: history,
      userRow: userRow,
      shell: shell,
      draftRevision: draftRevision,
      outcome: null
    };
  }

  function failExchange(exchange, outcome) {
    exchange.outcome = outcome;
    // The daily limit is not an answer: no Kalillac row, no Retry.
    if (outcome.dialog) {
      rejectForDailyLimit(exchange);
      return;
    }
    clearActions(exchange.shell);
    showNote(exchange.shell, outcome.message, outcome.kind);

    if (outcome.action === "retry") {
      addFailureAction(exchange.shell, "retry", function () { retryExchange(exchange); });
    } else if (outcome.action === "new-conversation") {
      addFailureAction(exchange.shell, "new-conversation", newTemporaryConversation);
    }

    if (outcome === OUTCOME_SESSION_ENDED) SESSION_ID = null;

    failedExchange = exchange;
    restoreDraft(exchange);
  }

  /* --- Files ------------------------------------------------------------
     Offered only when GET /api/files answers 200: files are enabled and this
     signed-in account has access. A reply may carry files Kalillac made; they
     are shown as download links built with DOM APIs (never HTML), each id
     checked against the server's format. Attachments are uploaded as the raw
     file body and sent with the next message as file_ids. */
  var FILE_ID_RE = /^[A-Za-z0-9_-]{22}$/;
  var MAX_UPLOAD_BYTES = 10 * 1024 * 1024;
  var FILE_KINDS = {
    "application/pdf": "PDF",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "Word",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "Excel",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "PowerPoint",
    "text/csv; charset=utf-8": "CSV",
    "text/markdown; charset=utf-8": "Markdown",
    "text/plain; charset=utf-8": "Text",
    "application/json": "JSON",
    "image/png": "PNG image",
    "image/jpeg": "JPEG image"
  };
  /* Images (a files deployment that also marks <html data-kalillac-images="on">): photos and
     screenshots can be attached too. The server keeps only its own clean copy of each; the
     attachment shows that copy as a small preview, fetched as a blob, never the file the
     visitor chose. */
  var IMAGES_OFFERED = document.documentElement.getAttribute("data-kalillac-images") === "on";
  var IMAGE_MEDIA = { "image/png": true, "image/jpeg": true };
  // A refused upload gets one fixed line; nothing from the response is shown.
  var UPLOAD_REFUSALS = {
    file_too_large: "That file is larger than 10 MB.",
    image_too_large: "That image is too large. Try a smaller one.",
    animated_image_unsupported: "Animated images can’t be attached. Try a still image.",
    unreadable_image: "That image couldn’t be read.",
    unsupported_type: "That type of file can’t be attached.",
    type_mismatch: "That file’s name doesn’t match its contents.",
    file_count_quota_exceeded: "Your files are full. Delete some to attach more.",
    storage_quota_exceeded: "Your files are full. Delete some to attach more."
  };
  var UPLOAD_FAILED = "Kalillac couldn’t attach that file. Please try again.";
  var attachmentList = document.getElementById("attachments");
  var attachStatus = document.getElementById("attach-status");
  // The attach button and its file chooser exist only on a files deployment: the page itself carries
  // neither, so an ordinary visitor's page exposes no upload control at all. The button stays hidden
  // until the server says this account may use files.
  var attachBtn = null;
  var attachInput = null;
  var attachTemplate = document.getElementById("attach-template");
  if (document.documentElement.getAttribute("data-kalillac-files") === "on" && attachTemplate
      && attachTemplate.content && attachTemplate.content.firstElementChild) {
    attachBtn = attachTemplate.content.firstElementChild.cloneNode(true);
    attachTemplate.parentNode.insertBefore(attachBtn, attachTemplate);
    attachInput = document.createElement("input");
    attachInput.type = "file";
    attachInput.id = "attach-input";
    attachInput.hidden = true;
    attachInput.accept = ".docx,.xlsx,.pptx,.pdf,.txt,.md,.csv,.json" +
      (IMAGES_OFFERED ? ",.png,.jpg,.jpeg,.webp,.gif" : "");
    attachBtn.parentNode.insertBefore(attachInput, attachBtn.nextSibling);
  }
  // The file menu and the chip for a format chosen in it: from their template, on a files deployment only.
  var fileMenu = null;
  var fileFormatChip = null;
  var fileMenuTemplate = document.getElementById("file-menu-template");
  if (attachBtn && fileMenuTemplate && fileMenuTemplate.content && attachmentList) {
    var fileMenuParts = fileMenuTemplate.content.cloneNode(true);
    fileMenu = fileMenuParts.querySelector("#file-menu");
    fileFormatChip = fileMenuParts.querySelector("#file-format");
    // The menu opens above the composer (positioned by CSS); in the page it follows the composer's box, so a
    // click in it is never taken for a click in the message box.
    attachmentList.parentNode.appendChild(fileMenu);
    attachmentList.parentNode.insertBefore(fileFormatChip, attachmentList);
  }
  var ATTACHED = [];   // [{id, filename, thumb}] for the next message; thumb: a blob URL or null

  function clearAttached() {
    ATTACHED.forEach(function (f) { if (f.thumb) URL.revokeObjectURL(f.thumb); });
    ATTACHED = [];
    renderAttachments();
  }

  function showAttachStatus(message) {
    if (!attachStatus) return;
    attachStatus.textContent = message || "";
    attachStatus.hidden = !message;
  }

  // The stored copy of an attached image, as a preview. Only a PNG or JPEG blob is shown.
  function loadThumb(entry) {
    accountRequest("/api/files/" + encodeURIComponent(entry.id), { method: "GET" }, "blob")
      .then(function (r) {
        var blob = r.ok ? r.body : null;
        if (!blob || !IMAGE_MEDIA[blob.type] || ATTACHED.indexOf(entry) === -1) return;
        entry.thumb = URL.createObjectURL(blob);
        renderAttachments();
      }, function () {});
  }

  function fileSize(bytes) {
    if (bytes >= 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(1) + " MB";
    return Math.max(1, Math.round(bytes / 1024)) + " KB";
  }

  function filesFrom(data) {
    if (!data || !Array.isArray(data.files)) return [];
    return data.files.filter(function (f) {
      return f && typeof f.id === "string" && FILE_ID_RE.test(f.id) &&
        typeof f.filename === "string" && f.filename && typeof f.size === "number";
    });
  }

  function renderFiles(shell, files) {
    if (!files.length) return;
    var list = document.createElement("ul");
    list.className = "file-list";
    list.setAttribute("aria-label", "Files from Kalillac");
    files.forEach(function (f) {
      var item = document.createElement("li");
      var link = document.createElement("a");
      link.className = "file-chip";
      link.href = "/api/files/" + encodeURIComponent(f.id);
      link.setAttribute("download", f.filename);
      var name = document.createElement("span");
      name.className = "file-name";
      name.textContent = f.filename;
      var meta = document.createElement("span");
      meta.className = "file-meta";
      meta.textContent = (FILE_KINDS[f.media_type] || "File") + " · " + fileSize(f.size);
      link.appendChild(name);
      link.appendChild(meta);
      item.appendChild(link);
      list.appendChild(item);
    });
    shell.bubble.appendChild(list);
  }

  // The kind of an attached file, from its name only (the server checked its contents when it was added).
  var ATTACH_KINDS = { pdf: "PDF", docx: "Word", xlsx: "Excel", pptx: "PowerPoint", txt: "Text", md: "Markdown",
                       csv: "CSV", json: "JSON", png: "Image", jpg: "Image", jpeg: "Image", webp: "Image",
                       gif: "Image" };
  var ICON_FILE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' +
    '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/></svg>';
  var ICON_REMOVE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" ' +
    'stroke-linecap="round" aria-hidden="true" focusable="false"><path d="M7 7l10 10M17 7L7 17"/></svg>';
  var attachHint = null;

  function attachKind(filename) {
    var dot = filename.lastIndexOf(".");
    var ext = dot === -1 ? "" : filename.slice(dot + 1).toLowerCase();
    return Object.prototype.hasOwnProperty.call(ATTACH_KINDS, ext) ? ATTACH_KINDS[ext] : "File";
  }

  /* What to do next, under the attached files: ask Kalillac, or summarize them in one explicit step.
     Choosing a file never sends anything; only Send or Summarize does. */
  function renderAttachHint() {
    if (!attachmentList) return;
    if (!attachHint) {
      attachHint = document.createElement("div");
      attachHint.className = "attach-hint";
      attachHint.id = "attach-hint";
      var text = document.createElement("span");
      text.className = "attach-hint-text";
      attachHint.appendChild(text);
      var summarize = document.createElement("button");
      summarize.type = "button";
      summarize.className = "attach-summarize";
      summarize.id = "attach-summarize";
      summarize.textContent = "Summarize";
      summarize.addEventListener("click", function () {
        if (!ATTACHED.length || inFlight) return;
        sendFixed(ATTACHED.length === 1 ? "Summarize the attached file." : "Summarize the attached files.");
      });
      attachHint.appendChild(summarize);
      attachmentList.parentNode.insertBefore(attachHint, attachmentList.nextSibling);
    }
    attachHint.firstChild.textContent = ATTACHED.length === 1
      ? "Ask Kalillac what to do with this file, or"
      : "Ask Kalillac what to do with these files, or";
    attachHint.lastChild.textContent = ATTACHED.length === 1 ? "Summarize file" : "Summarize files";
    attachHint.hidden = ATTACHED.length === 0;
  }

  function renderAttachments() {
    if (!attachmentList) return;
    while (attachmentList.firstChild) attachmentList.removeChild(attachmentList.firstChild);
    ATTACHED.forEach(function (f, index) {
      var item = document.createElement("li");
      item.className = "attachment";
      if (f.thumb) {
        var preview = document.createElement("img");
        preview.className = "attachment-thumb";
        preview.src = f.thumb;
        preview.alt = "";                 // The name beside it says what it is.
        item.appendChild(preview);
      } else {
        var icon = document.createElement("span");
        icon.className = "attachment-icon";
        icon.innerHTML = ICON_FILE;       // Fixed markup; nothing from the file.
        item.appendChild(icon);
      }
      var text = document.createElement("span");
      text.className = "attachment-text";
      var name = document.createElement("span");
      name.className = "attachment-name";
      name.textContent = f.filename;
      name.title = f.filename;
      var state = document.createElement("span");
      state.className = "attachment-state";
      state.textContent = attachKind(f.filename) + " · Ready";
      text.appendChild(name);
      text.appendChild(state);
      var remove = document.createElement("button");
      remove.type = "button";
      remove.className = "attachment-remove";
      remove.setAttribute("aria-label", "Remove " + f.filename);
      remove.innerHTML = ICON_REMOVE;
      remove.addEventListener("click", function () {
        var removed = ATTACHED.splice(index, 1)[0];
        if (removed && removed.thumb) URL.revokeObjectURL(removed.thumb);
        renderAttachments();
        input.focus();
      });
      item.appendChild(text);
      item.appendChild(remove);
      attachmentList.appendChild(item);
    });
    attachmentList.hidden = ATTACHED.length === 0;
    renderAttachHint();
  }

  /* --- Account link ------------------------------------------------------
     A deployment with accounts on marks the page
     (<html data-kalillac-accounts="on">); only then does the header link to
     the account pages, where the plan, billing and security settings live. It
     is plain navigation: this page makes no request for it and learns nothing
     about the visitor. On such a deployment the two plan refusals also say
     where the plan is shown. */
  var ACCOUNTS_OFFERED = document.documentElement.getAttribute("data-kalillac-accounts") === "on";
  var accountTemplate = document.getElementById("account-link-template");
  var accountLink = null;
  if (ACCOUNTS_OFFERED && accountTemplate && accountTemplate.content &&
      accountTemplate.content.firstElementChild) {
    accountLink = accountTemplate.content.firstElementChild.cloneNode(true);
    accountTemplate.parentNode.insertBefore(accountLink, accountTemplate);
  }
  /* The footer's plan. Without accounts every visitor uses Kalillac free, as the page says. With accounts
     the page states no plan until the server has said which one applies: Free for a visitor it reports as
     not signed in, and for a signed-in account its authoritative entitlement (GET /api/account/entitlements,
     asked once the account answer establishes a signed-in account: Phase 4C.3, with or without Spaces). */
  var appPlan = document.getElementById("app-plan");
  var PLAN_LABELS = { free: "Free · adults 18+", paid: "Kalillac Premium · adults 18+" };
  if (ACCOUNTS_OFFERED && appPlan) appPlan.textContent = "Adults 18+";

  var PLAN_TIER = null;    // The plan the server stated (free or paid), for My Spaces' plan card.

  function showPlan(tier) {
    if (appPlan && Object.prototype.hasOwnProperty.call(PLAN_LABELS, tier)) appPlan.textContent = PLAN_LABELS[tier];
    if (tier === "free" || tier === "paid") {
      PLAN_TIER = tier;
      renderDrawerPlan();
    }
  }

  function loadAccountPlan() {
    accountRequest("/api/account/entitlements", {
      method: "GET", credentials: "same-origin", cache: "no-store", redirect: "error",
      headers: { Accept: "application/json" }
    }, "text").then(function (r) {
      return r.status === 200 ? parseJson(r.body) : null;
    }).then(function (data) {
      var tier = data && data.entitlements && data.entitlements.tier;
      if (tier === "free" || tier === "paid") showPlan(tier);
    }, function () { /* no plan is stated */ });
  }

  /* --- The signed-in customer's greeting (Phase 4C.2) -------------------------------------------------
     A signed-in account is greeted by its display name above the empty workspace's question ("Hey there,
     FoxTrout!"). The name is shown only from a fresh answer to GET /api/account/me that this page is still
     waiting for: a browser can be shared, so the name never outlives the moment it was confirmed.
       * Hidden tab, leaving the page, Sign out: the name is removed at once and every question still on its
         way is forgotten (a new greeting generation), so a late answer can never bring it back.
       * Shown again: asked again, always (one question per return; no time-based shortcut). Until the answer
         arrives the workspace is neutral, exactly as for anyone else.
       * Any answer but a well-formed signed-in one with a usable name (401, 503, a network failure, malformed
         JSON, an unexpected shape, a non-JSON proxy page) leaves it neutral. A 401 also stops asking.
       * The empty workspace coming back (a new conversation) asks again rather than reshowing an old name.
     The name is text, isolated for direction, kept only in this page: never stored or sent anywhere. The same
     answer also tells the account boundary below whose content this page shows (Phase 4C.2 protected-state
     correction): the greeting is one of the things it withholds and gives back. */
  /* The signed-in account's preferences (Phase 4C.3), from the same GET /api/account/me answer that establishes the
     account: its default reasoning mode (the picker starts with it when the account may use it) and its response
     length (sent with each message when it is Concise or Detailed; Standard sends nothing, exactly as before). Kept
     in this page's memory only, for the account the latest answer named; a signed-out page has none. The owner the
     answer named is kept with them: the default reasoning is only ever read for that same account. */
  var accountPreferences = null;
  var RESPONSE_LENGTHS = ["concise", "standard", "detailed"];

  function rememberPreferences(data, owner) {
    var p = data && typeof data === "object" ? data.preferences : null;
    if (!p || typeof p !== "object") { accountPreferences = null; return; }
    accountPreferences = {
      owner: owner,
      reasoning_mode: typeof p.reasoning_mode === "string" && Object.prototype.hasOwnProperty.call(MODE_NAMES, p.reasoning_mode)
        ? p.reasoning_mode : null,
      response_length: RESPONSE_LENGTHS.indexOf(p.response_length) !== -1 ? p.response_length : "standard"
    };
  }

  // The response length a message is sent with: the signed-in account's Concise or Detailed, else nothing.
  function responseLengthToSend() {
    if (!accountPreferences || expectedAccount() === null || expectedAccount() === "anonymous") return null;
    var value = accountPreferences.response_length;
    return value === "concise" || value === "detailed" ? value : null;
  }

  var emptyGreeting = document.getElementById("empty-greeting");
  var greetingGeneration = 0;    // Every hide, leave, sign-out or new question starts a new one; answers carry theirs.
  var accountSignedIn = false;   // Whether the Spaces answer (or the latest account answer) showed an account.

  function hideGreeting() {
    if (!emptyGreeting) return;
    emptyGreeting.hidden = true;
    emptyGreeting.textContent = "";
  }

  // The name goes, and nothing asked before this moment may show one.
  function forgetGreeting() {
    greetingGeneration += 1;
    hideGreeting();
  }

  // The server validated the name; this only refuses what could never be one (controls, direction overrides,
  // markup characters), so nothing unexpected is ever shown.
  function greetableName(value) {
    return typeof value === "string" && value.length > 0 && value.length <= 64 &&
      !/[\u0000-\u001f\u007f-\u009f\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069<>&"]/.test(value);
  }

  function showGreeting(name) {
    if (!emptyGreeting) return;
    var who = document.createElement("bdi");
    who.className = "empty-greeting-name";
    who.textContent = name;
    emptyGreeting.textContent = "";
    emptyGreeting.appendChild(document.createTextNode("Hey there, "));
    emptyGreeting.appendChild(who);
    emptyGreeting.appendChild(document.createTextNode("!"));
    emptyGreeting.hidden = false;
  }

  // The empty workspace's greeting comes from the account's own question (askAccount, below).
  function loadGreeting() {
    if (!ACCOUNTS_OFFERED || !emptyGreeting || !accountSignedIn || accountHeld || document.visibilityState === "hidden") return;
    askAccount();
  }

  // Shown only from an answer to the question still current (no hide, leave or newer question since) while visible.
  function greetFrom(data, asked) {
    if (asked !== greetingGeneration || document.visibilityState === "hidden") return;
    var user = data && typeof data === "object" ? data.user : null;
    var name = user && typeof user === "object" ? user.display_name : null;
    if (greetableName(name)) showGreeting(name);
    else hideGreeting();
  }

  /* --- The account boundary (Phase 4C.2 protected-state correction) -------------------------------------
     What this page shows from or for an account belongs to the account the server named when it was shown: a
     Space's name and instructions, conversation titles, saved messages and new answers, file names and
     attachments, the plan and the greeting, and the temporary conversation and draft typed while it was signed in.
     One authentication generation guards all of it.
       * Every account request (accountRequest: Spaces, conversations, files, the plan, reasoning modes, the
         account itself) carries the generation it was asked in. An answer from an earlier generation is dropped
         before anything reads it: it never settles, so no callback of it runs. A message being sent or answered
         (the chat and Space replies) is dropped by the conversation epoch, which the boundary also advances.
       * A sign-in or sign-out in another window (the generic notice), this page's own sign-out, and a return from
         the back/forward cache (as the page is cached) start a new generation at once: everything protected leaves the page (the thread,
         the Space bar, the Spaces, confirmation and erase dialogs, the file menu, attachments, the chosen format,
         the draft, the greeting and the plan), a message still being answered is stopped (stopping the browser's
         request does not stop work the server has already accepted), and the composer is locked. What left is
         kept only in this page's memory, off the page, for the account it belonged to.
       * Then the server is asked (GET /api/account/me), and only its answer decides:
           - the same account as before: the page comes back, from fresh answers only. A saved conversation is
             read again from the server (its Space too); what this same account typed here and the server never
             had (the temporary conversation, the draft, attachments, a chosen format) is given back unchanged and
             unsent. Nothing is ever sent, saved or retried by itself.
           - another account, signed out, or an account this page had not yet established: nothing comes back. The
             page is replaced by a new /app/, so no state of the earlier account survives in it.
           - no reliable answer (a failure, an unexpected answer): nothing comes back, and the page says it could
             not confirm the account, with Try again.
       * On a return to view (all browsers, so also those without the notice) a signed-in page asks again; an
         answer naming another account than the one whose content is shown withdraws it the same way.
       * Only the latest question decides (Phase 4C.2 response-ordering correction). Every question about the
         account supersedes all earlier ones from the moment it is asked, whatever the page shows then (covered,
         withheld, a restoration under way): an earlier question's answer does nothing, whenever it arrives and
         whatever it says. What an answer starts (reading a saved conversation again, giving back a draft) belongs
         to that question and is abandoned as soon as a newer one is asked. A latest answer that could not establish
         the account leaves nothing of an account on the page.
     The notice establishes nothing and grants nothing: only the server's answer does. Nothing here is stored or
     sent anywhere; the account's id is compared in this page's memory only. */
  var ACCOUNT_SIGNED_OUT = "signed-out";
  var ACCOUNT_CHECKING = "Checking which account is signed in…";
  var ACCOUNT_UNCONFIRMED = "Kalillac couldn’t confirm which account is signed in, so nothing from it is shown.";
  var authGeneration = 0;        // Every authentication change starts a new one; account answers carry theirs.
  var accountOwner = null;       // Whose content this page shows: "account:<id>", ACCOUNT_SIGNED_OUT, or null (unknown).
  var accountHeld = null;        // While the account is being confirmed: what left the page, and whose it was.
  var accountReplacing = false;  // Another account: the page is being replaced; nothing more happens here.
  var accountCovered = false;    // Back in view: nothing protected is shown until the server names the account again.
  var accountAsked = 0;          // The latest question's number (askAccount): only its answer may change anything.
  var accountCoveredFrom = 0;    // The first question asked after the cover.
  var accountCoverStatus = null; // Shows "Checking" if the answer takes a moment (no flash on a quick return).
  var accountCheckTimer = null;
  var activeExchange = null;     // The message being answered, if any (set when its request starts).
  var accountCheck = document.getElementById("account-check");
  var accountCheckText = document.getElementById("account-check-text");
  var accountCheckRetry = document.getElementById("account-check-retry");

  function never() {
    return new Promise(function () {});
  }

  /* Account binding (Phase 4C.2 chat account binding). Every account-associated request names whom this page shows
     (X-Kalillac-Account): the account id the latest answer established, or "anonymous" for a page that shows no
     account. The server compares it with the session the request actually presents and refuses another one (409
     account_changed) before any work: an anonymous draft or file never becomes a signed-in account's, and one
     account's message never runs for another, because another window signed in or out meanwhile. The name only
     narrows what the session may do; it never signs anyone in. Before the first answer (the page's own first
     questions) nothing is named. Kept in this page's memory only: never stored, never in an address. */
  var ACCOUNT_HEADER = "X-Kalillac-Account";
  var ACCOUNT_CHANGED = "account_changed";

  function expectedAccount() {
    if (!ACCOUNTS_OFFERED) return null;
    if (accountOwner === ACCOUNT_SIGNED_OUT) return "anonymous";
    if (typeof accountOwner === "string" && accountOwner.indexOf("account:") === 0) return accountOwner.slice(8);
    return null;
  }

  /* Not yet established (Phase 4C.2 initial authentication): on an accounts deployment no answer has yet said whom
     this page shows. That is its own state, never "anonymous" and never Free: the page asks GET /api/account/me as it
     loads (on every accounts deployment, with or without Spaces), and until a reliable answer arrives nothing
     account-associated is read, sent, uploaded or shown, the composer is locked (as while an account is confirmed),
     and every account read waits for the answer and then goes out naming it. A failed answer leaves the page in this
     state with the plain "couldn't confirm" notice and Try again; nothing is retried on a timer. */
  var accountWaiting = [];        // What waits for the first answer: run, in order, once the account is established.
  var accountFirstFailed = false; // The first answer could not establish the account (a homepage message is then late).
  var accountCheckDelay = null;   // "Checking…" appears only if the first answer takes a moment.
  var establishedEmail = null;    // The address the latest reliable answer named: for a homepage message's origin only.

  function accountUnresolved() {
    return ACCOUNTS_OFFERED && accountOwner === null;
  }

  // Runs `run` now, or once this page has established whom it shows.
  function whenAccountKnown(run) {
    if (accountUnresolved()) accountWaiting.push(run);
    else run();
  }

  // The first reliable answer: the composer unlocks, what waited goes out (naming the account), and a message the
  // homepage handed over is decided (handoffCheckpoint).
  function accountEstablished() {
    if (accountCheckDelay !== null) clearTimeout(accountCheckDelay);
    accountCheckDelay = null;
    if (!accountHeld && !accountCovered) hideAccountCheck();
    input.readOnly = inFlight || !hasAuthority() || accountWithheld();
    syncSendEnabled();
    var waiting = accountWaiting;
    accountWaiting = [];
    for (var i = 0; i < waiting.length; i++) waiting[i]();
    handoffCheckpoint();
  }

  // The page's first question, asked as it loads (accounts deployments only).
  function startAccountCheck() {
    input.readOnly = true;                     // Locked (accountWithheld) until the first reliable answer.
    syncSendEnabled();
    askAccount();
    accountCheckDelay = setTimeout(function () {
      accountCheckDelay = null;
      if (accountUnresolved() && accountCheck && accountCheck.hidden) showAccountCheck(ACCOUNT_CHECKING, false);
    }, 400);
  }

  // The request's headers, with the account it is made for when there is one.
  function boundHeaders(headers, expected) {
    var bound = {};
    for (var name in headers || {}) {
      if (Object.prototype.hasOwnProperty.call(headers, name)) bound[name] = headers[name];
    }
    if (expected !== null) bound[ACCOUNT_HEADER] = expected;
    return bound;
  }

  // Whether an answer to a request that named its account says that account is no longer the browser's.
  function accountChangedAnswer(status, data) {
    return status === 409 && !!data && data.error === ACCOUNT_CHANGED;
  }

  /* A 401 to a request that named an ACCOUNT: that account has no live session in this browser any more (signed out
     or ended elsewhere). Decided by the status alone, whatever the body says or whether it can be read at all (JSON
     with any shape, empty, malformed, text, HTML, a failed read), and before the body is read. A 401 to a request
     naming "anonymous", or naming no one (the account question itself, a deployment without accounts), is an ordinary
     answer: that page shows no account. */
  function boundAccountRefused(status, expected) {
    return status === 401 && typeof expected === "string" && expected !== "anonymous";
  }

  /* Whether an answer to a request made for `expected` says the page's account is no longer this browser's: another
     account (409 account_changed), or, for a request that named an account, any 401 (boundAccountRefused). */
  function accountLostAnswer(status, data, expected) {
    if (expected === null || expected === undefined) return false;
    return accountChangedAnswer(status, data) || boundAccountRefused(status, expected);
  }

  /* The server says the browser's session is no longer this page's account (or no longer none). As after a notice:
     everything of the account leaves the page at once (a message being answered is stopped, never sent again),
     nothing more is sent for it, and the server is asked again who is signed in. Only that answer decides: the same
     account (or still none) gets back what it had here, exactly as it was and unsent; anything else replaces the
     page. Nothing is retried or carried to another account. */
  function accountChanged() {
    if (accountReplacing || !ACCOUNTS_OFFERED) return;
    withholdAccountContent();
    askAccount();
  }

  // A request made for the signed-in account. Its answer (status, type and body, read as text or a blob) is used
  // only if no authentication change happened since it was asked; otherwise it never settles. It names the account
  // it is made for (unbound: the account question itself; before the first answer it waits), and a current answer
  // that the account is no longer this browser's (409 account_changed, or 401 to a request that named an account)
  // starts the account check instead of reaching the caller.
  // settled (optional): told when the server has answered (its status) or the request failed (null), whether or not the
  // answer still reaches the caller (a conversation creation's request guard needs to know).
  function accountRequest(url, init, as, unbound, settled) {
    // Nothing that changes anything is sent while the account is being confirmed (covered, or withheld), however
    // it was triggered: the controls that lead here are closed or hidden then, and this rule does not rest on that.
    // Reading goes on (the question itself, and reading a saved conversation again for the same account).
    if (accountWithheld() && init && init.method && init.method !== "GET") {
      return Promise.reject(new Error("account not confirmed"));
    }
    if (!unbound && accountUnresolved()) {
      // Not yet established: a read waits for the first answer and then goes out naming it (never unnamed).
      return new Promise(function (resolve, reject) {
        accountWaiting.push(function () { accountRequest(url, init, as, unbound, settled).then(resolve, reject); });
      });
    }
    var expected = unbound ? null : expectedAccount();
    if (expected !== null) {
      var named = {};
      for (var key in init) {
        if (Object.prototype.hasOwnProperty.call(init, key)) named[key] = init[key];
      }
      named.headers = boundHeaders(init.headers, expected);
      init = named;
    }
    var asked = authGeneration;
    var question = accountAsked;
    var current = function () { return asked === authGeneration; };
    var response = fetch(url, init);
    if (typeof settled === "function") {
      response.then(function (res) { settled(res.status); }, function () { settled(null); });
    }
    return response.then(function (res) {
      if (!current()) return never();
      var type = (res.headers.get("Content-Type") || "").toLowerCase();
      if (boundAccountRefused(res.status, expected) && question === accountAsked) {
        // Current, and decided by the status alone: the body is not needed (nor trusted to be readable).
        accountChanged();
        return never();
      }
      if (expected !== null && (res.status === 409 || res.status === 401)) {
        return res.text().then(function (text) {
          if (!current()) return never();
          // Only a request made since the latest account question may start a new one: an older refusal was
          // already overtaken by that question's answer (latest wins), and reaches its caller as an ordinary failure.
          if (accountLostAnswer(res.status, parseJson(text), expected) && question === accountAsked) {
            accountChanged();
            return never();
          }
          return { status: res.status, ok: res.ok, type: type, body: as === "blob" ? new Blob([text]) : text };
        }, function (err) {
          if (!current()) return never();
          throw err;
        });
      }
      return (as === "blob" ? res.blob() : res.text()).then(function (body) {
        if (!current()) return never();
        return { status: res.status, ok: res.ok, type: type, body: body };
      }, function (err) {
        if (!current()) return never();
        throw err;
      });
    }, function (err) {
      if (!current()) return never();
      throw err;
    });
  }

  // Whom GET /api/account/me names: "account:<id>", ACCOUNT_SIGNED_OUT (a 401), or null (no reliable answer).
  function ownerFrom(r) {
    if (r.status === 401) return ACCOUNT_SIGNED_OUT;
    if (r.status !== 200 || r.type.indexOf("application/json") !== 0) return null;
    var data = parseJson(r.body);
    var user = data && typeof data === "object" ? data.user : null;
    var id = user && typeof user === "object" ? user.id : null;
    return typeof id === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(id) ? "account:" + id : null;
  }

  // The one question about who is signed in. Its answer establishes whose content this page shows, decides what
  // happens to withheld content, and greets the account on the empty workspace. Asking supersedes every earlier
  // question at once: from here on only this one's answer (or a later one's) can change anything.
  function askAccount() {
    if (!ACCOUNTS_OFFERED || accountReplacing) return;
    forgetGreeting();
    var asked = greetingGeneration;
    var question = ++accountAsked;
    accountRequest("/api/account/me", {
      method: "GET", credentials: "same-origin", cache: "no-store", redirect: "error",
      headers: { Accept: "application/json" }
    }, "text", true).then(function (r) {
      var owner = ownerFrom(r);
      accountAnswered(owner, owner !== null && owner !== ACCOUNT_SIGNED_OUT ? parseJson(r.body) : null, asked, question);
    }, function () {
      accountAnswered(null, null, asked, question);
    });
  }

  function accountAnswered(owner, data, asked, question) {
    if (accountReplacing) return;
    // Superseded: a newer question has been asked since this one. Its answer, successful or not, early or late,
    // changes nothing: it uncovers nothing, restores nothing, unlocks nothing and establishes nobody.
    if (question !== accountAsked) return;
    // Covered: only an answer to a question asked since the return decides; an earlier one may predate a change.
    if (accountCovered && !accountHeld && question < accountCoveredFrom) return;
    // The address this current answer named (memory only): what a homepage message's origin is compared with.
    var user = owner !== null && owner !== ACCOUNT_SIGNED_OUT && data && typeof data === "object" ? data.user : null;
    establishedEmail = user && typeof user === "object" && typeof user.email === "string" ? user.email : null;
    if (owner === ACCOUNT_SIGNED_OUT) accountSignedIn = false;     // No more questions until a change is heard.
    else if (owner !== null) accountSignedIn = true;
    // Phase 4C.3: this current answer's preferences (only an account's own answer has any).
    if (owner !== null && owner !== ACCOUNT_SIGNED_OUT) rememberPreferences(data, owner);
    else if (owner === ACCOUNT_SIGNED_OUT) accountPreferences = null;
    if (accountHeld) {
      settleWithheld(owner, data, asked, question);
      return;
    }
    if (accountCovered) {
      if (owner === null) {
        // The account could not be established: nothing of what was shown stays on the page (withheld, as after a
        // notice), and the page says so, with Try again. Only the same account's answer brings it back.
        withholdAccountContent();
        uncoverAccountContent();
        showAccountCheck(ACCOUNT_UNCONFIRMED, true);
        return;
      }
      if (accountOwner === null || owner !== accountOwner) {
        withholdAccountContent();
        uncoverAccountContent();
        replacePage();
        return;
      }
      uncoverAccountContent();       // The same account, confirmed now: what it had on screen is shown again.
    }
    if (owner === null && accountOwner === null) {
      // The first answer could not establish the account. Nothing is assumed (never anonymous, never Free): the page
      // stays locked and says so, with Try again; a return to view asks again too.
      if (accountCheckDelay !== null) clearTimeout(accountCheckDelay);
      accountCheckDelay = null;
      accountFirstFailed = true;
      if (pendingHandoff !== null) pendingHandoff.automatic = false;   // Never sent by itself after a failed check.
      if (ACCOUNTS_OFFERED) showAccountCheck(ACCOUNT_UNCONFIRMED, true);
      return;
    }
    if (owner === null && accountOwner !== null && accountOwner !== ACCOUNT_SIGNED_OUT) {
      // The latest question could not establish the account while an account's content is on the page (asked
      // without a cover: a new empty workspace, the Spaces answer): the same as on a return. Nothing of it stays.
      withholdAccountContent();
      showAccountCheck(ACCOUNT_UNCONFIRMED, true);
      return;
    }
    if (owner !== null && accountOwner !== null && owner !== accountOwner) {
      // Another account than the one whose content is shown (a change this page was not told about).
      withholdAccountContent();
      replacePage();
      return;
    }
    var first = accountOwner === null && owner !== null;
    if (owner !== null) accountOwner = owner;
    greetFrom(data, asked);
    followAccountMode();            // A new conversation no mode was chosen in: this same account's current default.
    if (first) {
      // Phase 4C.3: the account menu and the plan follow the account answer itself, whether or not Spaces is offered.
      if (owner === ACCOUNT_SIGNED_OUT) showPlan("free");
      else {
        showAccountMenu();
        loadAccountPlan();
      }
      accountEstablished();
    }
    else handoffCheckpoint();       // Confirmed again (same account): a pending homepage message is decided afresh.
  }

  function showAccountCheck(text, retry) {
    if (!accountCheck || !accountCheckText) return;
    accountCheckText.textContent = text;
    if (accountCheckRetry) accountCheckRetry.hidden = !retry;
    accountCheck.hidden = false;
  }

  function hideAccountCheck() {
    if (!accountCheck) return;
    accountCheck.hidden = true;
    if (accountCheckText) accountCheckText.textContent = "";
    if (accountCheckRetry) accountCheckRetry.hidden = true;
  }

  /* A return to view (in every browser, so also one that cannot hear the notice): until the server names the account
     again, nothing protected is rendered, reachable or read out (app.css hides it under this mark), dialogs and menus
     close, and the composer is locked. A message being answered goes on (a return is not a known change). The answer
     decides: the same account uncovers; another account, signed out or an account never established withholds and
     replaces the page; no reliable answer withholds everything (as after a notice) and offers Try again. */
  function coverAccountContent() {
    if (accountCovered || accountHeld || accountReplacing) return;
    accountCovered = true;
    accountCoveredFrom = accountAsked + 1;
    document.documentElement.setAttribute("data-account-check", "pending");
    leavePending = null;
    if (leaveDialog && leaveDialog.open && typeof leaveDialog.close === "function") leaveDialog.close();
    if (eraseDialog && eraseDialog.open && typeof eraseDialog.close === "function") eraseDialog.close();
    if (spacesDialog) closeSpacesDialog();
    abandonTransition();
    closeDrawer(false);
    closeFileMenu(false);
    input.readOnly = true;
    syncSendEnabled();
    if (accountCoverStatus !== null) clearTimeout(accountCoverStatus);
    accountCoverStatus = setTimeout(function () {
      accountCoverStatus = null;
      if (accountCovered && !accountHeld) showAccountCheck(ACCOUNT_CHECKING, false);
    }, 400);
  }

  function uncoverAccountContent() {
    if (!accountCovered) return;
    accountCovered = false;
    if (accountCoverStatus !== null) clearTimeout(accountCoverStatus);
    accountCoverStatus = null;
    document.documentElement.removeAttribute("data-account-check");
    if (!accountHeld) hideAccountCheck();
    navAfterCheck();
    input.readOnly = inFlight || !hasAuthority() || !!accountHeld;
    syncSendEnabled();
    resumeParkedCreation();          // A creation answered during the check: decided now, for the same account.
    leaveGoneConversation();         // A conversation deleted during the check is left now (the same account).
  }

  function accountWithheld() {
    return !!accountHeld || accountCovered || accountUnresolved();
  }

  // Everything protected leaves the page at once, and every account answer still on its way is dropped.
  function withholdAccountContent() {
    authGeneration += 1;
    forgetGreeting();
    if (accountHeld || accountReplacing) return;     // Already off the page: nothing was shown since.
    // Not yet established: nothing of an account was read, shown or sent (it all waits for the first answer), so there
    // is nothing to hold. The page stays locked; the next question's answer establishes it.
    if (accountUnresolved()) return;
    var held = { owner: accountOwner };

    // A message still being answered is stopped; its answer, whenever it comes, changes nothing.
    var stopped = inFlight ? activeExchange : null;
    conversationEpoch += 1;
    if (controller) {
      try { controller.abort(); } catch (e) { /* already settled */ }
    }
    controller = null;
    activeExchange = null;
    // A temporary message reads as stopped (with Retry) if this account comes back; a Space message is read again
    // from the server instead, which shows it if it was saved.
    if (stopped && !SPACE) failExchange(stopped, OUTCOME_STOPPED);

    // Every dialog and menu that can show the account's content, or act on it, closes.
    leavePending = null;
    if (leaveDialog && leaveDialog.open && typeof leaveDialog.close === "function") leaveDialog.close();
    if (eraseDialog && eraseDialog.open && typeof eraseDialog.close === "function") eraseDialog.close();
    if (spacesDialog) closeSpacesDialog();
    abandonTransition();
    closeDrawer(false);
    navReset();                                      // My Spaces forgets every name it showed.
    closeFileMenu(false);
    if (attachBtn) attachBtn.disabled = false;       // An upload's answer is dropped with the rest.
    // So is a new Space conversation's: its answer never reaches this page now (accountRequest). The wait on screen
    // ends here; the request stays this account's until it ends (an answer the server already gave, unread, is
    // uncertain now), so the same account, back on this page, makes no second one meanwhile. What this page created
    // for the account is forgotten with the rest.
    for (var owner in CREATIONS) {
      if (!Object.prototype.hasOwnProperty.call(CREATIONS, owner)) continue;
      if (CREATIONS[owner].outcome === null && CREATIONS[owner].responded) settleCreation(CREATIONS[owner], "uncertain");
    }
    if (creating) abandonCreation(creating);
    CREATED = [];
    DELETED = [];
    creationNotice = null;

    // The composer's selections and the draft.
    held.draft = input.value;
    held.attached = ATTACHED;
    ATTACHED = [];
    renderAttachments();
    held.format = FILE_FORMAT;
    setFileFormat(null);
    showAttachStatus("");
    input.value = "";
    draftRevision++;

    // The Space (only which one: its content is read again, if this account comes back).
    held.space = SPACE ? { space: SPACE.space, conversation: SPACE.conversation } : null;
    if (SPACE) {
      var restore = SPACE.restore;
      SPACE = null;
      spaceBar.hidden = true;
      showSpaceBarNames();
      setSaveState("auto");
      if (sessionStatus) sessionStatus.hidden = false;
      if (eraseBtn) eraseBtn.hidden = false;
      if (modePicker && restore.picker !== null) modePicker.hidden = restore.picker;
    }

    // The conversation on screen, off the page.
    held.turns = TURNS;
    TURNS = [];
    held.sessionId = SESSION_ID;
    SESSION_ID = null;
    held.failed = failedExchange;
    failedExchange = null;
    held.empty = !!(emptyState && emptyState.parentNode);
    if (held.empty) emptyState.parentNode.removeChild(emptyState);
    held.nodes = document.createDocumentFragment();
    while (thread.firstChild) held.nodes.appendChild(thread.firstChild);

    accountHeld = held;
    uncoverAccountContent();                         // Off the page now, so no longer merely covered.
    showEmptyState();                                // Neutral: no greeting while the account is confirmed.
    if (ACCOUNTS_OFFERED && appPlan) appPlan.textContent = "Adults 18+";
    PLAN_TIER = null;
    renderDrawerPlan();
    syncAccountLinks();
    setBusy(false);
    autoGrow();
    syncSendEnabled();
    showAccountCheck(ACCOUNT_CHECKING, false);
  }

  // Another account (or none, or one never established): a new page, with nothing of the earlier one.
  function replacePage() {
    accountReplacing = true;
    showAccountCheck(ACCOUNT_CHECKING, false);
    window.location.replace("/app/");
  }

  // Called only with the latest question's answer (accountAnswered). What it starts stays bound to that question.
  function settleWithheld(owner, data, asked, question) {
    var held = accountHeld;
    if (owner === null) {                            // Not established: nothing comes back.
      showAccountCheck(ACCOUNT_UNCONFIRMED, true);
      return;
    }
    if (held.owner === null || owner !== held.owner) {
      replacePage();
      return;
    }
    accountOwner = owner;
    if (!held.space) {
      // The temporary conversation this same account had here, as it was.
      if (!held.empty) {
        hideEmptyState();
        thread.appendChild(held.nodes);
      }
      TURNS = held.turns;
      SESSION_ID = held.sessionId;
      failedExchange = held.failed;
      giveBack(held, data, asked);
      return;
    }
    // A saved conversation: read again, its Space too, and shown only as the server has it now.
    var space = held.space.space;
    var conversation = held.space.conversation;
    var reopened = function (s, c) {
      // The re-read belongs to the question that authorized it. A newer question (a return to view, Try again, the
      // check after a notice) supersedes it: these answers then restore nothing, and the newer answer starts over.
      if (accountHeld !== held || question !== accountAsked || accountReplacing) return;
      var fresh = s && s.status === 200 && s.data && s.data.space;
      var saved = c && c.status === 200 && c.data;
      // Never one deleted since (its 204 may have come while the account was being confirmed, after this read).
      if (fresh && fresh.id === space.id && validName(fresh.name, SPACE_NAME_MAX) && saved &&
          Array.isArray(saved.messages) && !destinationGone(space.id, conversation.id)) {
        var now = saved.conversation;
        accountHeld = null;
        enterSpace({ id: space.id, name: fresh.name },
                   { id: conversation.id, title: now && now.id === conversation.id && validName(now.title, SPACE_TITLE_MAX)
                       ? now.title : null },
                   saved.messages, earlierCursor(saved.next_before_seq));
      }
      giveBack(held, data, asked);
      // Not entered because it was deleted: said beside the message box, as when it is left (leaveGoneConversation).
      if (!SPACE && destinationGone(space.id, conversation.id)) showHandoffNotice(COPY_CONVERSATION_GONE);
    };
    spacesRequest("GET", spaceUrl(space.id)).then(function (s) {
      if (s.status !== 200) return reopened(s, null);
      return spacesRequest("GET", spaceUrl(space.id, "/conversations/" + conversation.id + "?limit=" + SPACE_MESSAGES_MAX))
        .then(function (c) { reopened(s, c); });
    }).then(null, function () { reopened(null, null); });
  }

  // What this same account typed here and the server never had: given back as it was, never sent.
  function giveBack(held, data, asked) {
    accountHeld = null;
    hideAccountCheck();
    ATTACHED = held.attached;
    renderAttachments();
    setFileFormat(held.format);
    if (input.value === "" && held.draft) {
      input.value = held.draft;
      draftRevision++;
    }
    setBusy(false);
    autoGrow();
    syncSendEnabled();
    syncAccountLinks();
    if (emptyState && emptyState.parentNode) greetFrom(data, asked);
    followAccountMode();
    // The account's own answers: asked again (the plan always, the rest if an answer was dropped).
    if (accountSignedIn) loadAccountPlan();
    else if (ACCOUNTS_OFFERED && accountOwner === ACCOUNT_SIGNED_OUT) showPlan("free");
    if (askSpacesAccess && !spacesAnswered && spacesAskedIn !== authGeneration) askSpacesAccess();
    navAfterCheck();
    if (askFileAccess && FILE_ACCESS === "unknown" && fileAccessAskedIn !== authGeneration) askFileAccess();
    if (REASONING_OFFERED && modePicker && !modesKnown && modesAskedIn !== authGeneration) askAllowedModes(0);
    handoffCheckpoint();            // The same account confirmed again: a pending homepage message is decided afresh.
  }

  // A burst of notices asks once, after a short quiet moment.
  function scheduleAccountCheck() {
    if (accountCheckTimer !== null) clearTimeout(accountCheckTimer);
    accountCheckTimer = setTimeout(function () {
      accountCheckTimer = null;
      askAccount();
    }, 120);
  }

  // A return to the page asks at once (and replaces a check still waiting for its quiet moment).
  function askAccountNow() {
    if (accountCheckTimer !== null) clearTimeout(accountCheckTimer);
    accountCheckTimer = null;
    askAccount();
  }

  if (accountCheckRetry) {
    accountCheckRetry.addEventListener("click", function () {
      if ((!accountHeld && !accountUnresolved()) || accountReplacing) return;
      showAccountCheck(ACCOUNT_CHECKING, false);
      askAccount();
    });
  }

  /* Another window of this browser signs in or out (Phase 4C.2 final correction). The account pages and this chat
     send one generic word, "auth-changed", on a same-origin BroadcastChannel once the server has confirmed a sign-in
     or sign-out (site/src/auth-signal.ts). It carries nothing about the account and is never stored. Hearing it,
     everything protected leaves the page at once and every answer still on its way is dropped (the account
     boundary above); then, after a short quiet moment (a burst of notices asks once), this page asks the server,
     which alone decides what comes back. The notice itself establishes nothing, this page never repeats it, and
     anything but the exact word is ignored. Without BroadcastChannel nothing is sent or heard, and the page's own
     checks below still apply. */
  var AUTH_CHANNEL_NAME = "kalillac-account";
  var AUTH_CHANGED = "auth-changed";
  var authChannel = null;
  try {
    authChannel = typeof BroadcastChannel === "function" ? new BroadcastChannel(AUTH_CHANNEL_NAME) : null;
  } catch (e) {
    authChannel = null;
  }

  function announceAuthChange() {
    try {
      if (authChannel) authChannel.postMessage(AUTH_CHANGED);
    } catch (e) { /* the other windows will ask on their own next check */ }
  }

  function onAuthChanged(event) {
    if (event.data !== AUTH_CHANGED) return;
    withholdAccountContent();
    scheduleAccountCheck();
  }

  if (ACCOUNTS_OFFERED && authChannel) authChannel.addEventListener("message", onAuthChanged);

  if (ACCOUNTS_OFFERED) {
    window.addEventListener("pagehide", function (event) {
      forgetGreeting();
      // Into the back/forward cache: nothing of the account stays on the copy that could be shown again. Coming
      // back, the page returns to view (below) and asks at once whose content it may show.
      if (event && event.persisted) withholdAccountContent();
    });
    var wasHidden = document.visibilityState === "hidden";
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "hidden") {
        wasHidden = true;
        forgetGreeting();
        return;
      }
      var returned = wasHidden;
      wasHidden = false;
      // Withheld: the account is confirmed now. A signed-in page back in view after being hidden: covered at once,
      // and asked whose it is (in every browser, so also in one that cannot hear the notice). Otherwise the empty
      // workspace's greeting is asked again, as before.
      if (accountHeld) askAccountNow();
      else if (returned && accountUnresolved()) askAccountNow();   // Not yet established: ask again on return.
      else if (returned && accountSignedIn) {
        coverAccountContent();
        askAccountNow();
      } else if (emptyState && emptyState.parentNode) loadGreeting();
    });
  }

  if (ACCOUNTS_OFFERED) {
    ERROR_OUTCOMES.reasoning_mode_not_allowed = {
      message: "That reasoning mode isn't part of this account's plan. Account shows your plan.",
      kind: "error", action: null
    };
    ERROR_OUTCOMES.files_require_premium = {
      message: "Files aren't part of this account's plan. Account shows your plan.",
      kind: "error", action: null
    };
  }

  /* --- Reasoning modes ---------------------------------------------------
     A deployment with reasoning modes on marks the page
     (<html data-kalillac-reasoning="on">); only then is the picker shown and a
     mode sent. The server decides what each mode means and who may use it; a
     refusal arrives as the fixed reasoning_mode_not_allowed copy. The choice
     lives only as long as the page: nothing is stored in the browser. */
  var modePicker = document.getElementById("mode-picker");
  var REASONING_OFFERED = document.documentElement.getAttribute("data-kalillac-reasoning") === "on";
  var reasoningMode = null;

  function modeOptions() {
    return modePicker ? Array.prototype.slice.call(modePicker.querySelectorAll(".mode-option")) : [];
  }

  function selectMode(mode, focus) {
    var options = modeOptions();
    var chosen = options.filter(function (o) { return o.getAttribute("data-mode") === mode; })[0];
    if (!chosen) return;
    options.forEach(function (o) {
      var on = o === chosen;
      o.setAttribute("aria-checked", on ? "true" : "false");
      o.tabIndex = on ? 0 : -1;
    });
    reasoningMode = mode;
    if (modeNote && noteMode) modeNoteText.textContent = modeNoteFor(noteMode);   // "Your message will use ..."
    if (focus) chosen.focus();
  }

  /* Which modes this browser may use, from GET /api/chat/reasoning-modes: the server applies exactly the
     rule it uses for every request (paid modes only with a verified Premium plan). A mode outside the
     answer is shown, marked unavailable, and cannot be chosen; the selection is always a mode the next
     request will run with, and the server's default is selected first.

     Until that answer arrives, and whenever it cannot be had (a failed or malformed answer, a lost
     connection), nothing is guessed: no mode is selected or selectable, every mode is shown disabled, and
     no mode is sent, so the request runs the server's own default, which every plan may use. A failure says
     so beside the picker (never mentioning Premium) and the question is asked again a few times; only a
     real answer ever enables a mode. The server still decides every request.

     Why a mode is unavailable is said only as the server's answer establishes it: "premium" lists the modes
     a Premium plan adds on this deployment. A mode in neither list is not offered here to anyone, and is
     never described as something an upgrade would unlock. */
  var MODE_NAMES = { quick: "Quick", balanced: "Balanced", deep: "Deep" };
  var MODE_LOCK = '<svg class="mode-lock" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' +
    '<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>';
  var modeNote = null;

  function modeAvailable(option) {
    return modesKnown && option.getAttribute("aria-disabled") !== "true";
  }

  var modesKnown = false;       // Whether the server has said which modes this browser may use.
  var modeStatus = null;        // Beside the picker while that is not known: why no mode can be chosen.
  var MODES_PENDING = "Reasoning options are still loading. Your message will use Kalillac’s default reasoning.";
  var MODES_UNKNOWN = "Reasoning options couldn’t be loaded. Your message will use Kalillac’s default reasoning.";
  var MODE_RETRY_DELAYS = [2000, 6000, 15000];     // A passing failure (a restart, a dropped connection).

  function showModeStatus(text) {
    if (!modeStatus) {
      modeStatus = document.createElement("p");
      modeStatus.className = "mode-note";
      modeStatus.id = "mode-status";
      modeStatus.setAttribute("role", "status");
      modePicker.parentNode.insertBefore(modeStatus, modePicker.nextSibling);
    }
    modeStatus.textContent = text || "";
    modeStatus.hidden = !text;
  }

  // No selection and nothing selectable: the page's own markup marks one mode checked, which the server has
  // not confirmed. The first mode stays in the tab order, so the disabled group can still be read.
  function holdModes() {
    reasoningMode = null;
    modePicker.setAttribute("aria-busy", "true");
    modeOptions().forEach(function (option, index) {
      option.setAttribute("aria-checked", "false");
      option.setAttribute("aria-disabled", "true");
      option.classList.add("is-unavailable");
      option.tabIndex = index === 0 ? 0 : -1;
    });
  }

  function releaseModes() {
    modePicker.removeAttribute("aria-busy");
    modeOptions().forEach(function (option) {
      option.removeAttribute("aria-disabled");
      option.classList.remove("is-unavailable");
    });
  }

  var modeNoteText = null;
  var modesDialog = document.getElementById("modes-dialog");
  var modesClose = document.getElementById("modes-close");
  var modesExplore = document.getElementById("modes-explore");
  var modesPlan = document.getElementById("modes-dialog-plan");
  var modeLearn = null;
  var premiumModes = [];        // Modes the server says a Premium plan adds here.
  var unavailableModes = [];    // Modes shown but not usable by this browser, in the picker's order.
  var noteMode = null;          // The unavailable mode the note is about.

  function modeIsPremium(mode) {
    return premiumModes.indexOf(mode) !== -1;
  }

  // "Deep", "Balanced and Deep".
  function modeNamesOf(modes) {
    var names = modes.map(function (m) { return MODE_NAMES[m]; });
    return names.length > 1 ? names.slice(0, -1).join(", ") + " and " + names[names.length - 1] : names[0] || "";
  }

  function modeNoteFor(mode) {
    return MODE_NAMES[mode] + (modeIsPremium(mode) ? " reasoning is part of Kalillac Premium." :
                                                    " reasoning isn’t available right now.") +
           " Your message will use " + MODE_NAMES[reasoningMode] + ".";
  }

  /* Learn more: what each mode is, in a small modal dialog. Escape and Close both close it, and focus
     returns to Learn more. Its descriptions are fixed copy (index.html); what it says about availability
     follows the server: a mode Premium adds is marked Premium, with the way to the plan and billing page
     (on an accounts deployment, in a new tab so the conversation on this screen is not lost); a mode this
     deployment does not offer is marked unavailable, with no mention of an upgrade. */
  function openModesDialog() {
    if (!modesDialog) return;
    var locked = unavailableModes.filter(modeIsPremium);
    var unoffered = unavailableModes.filter(function (m) { return !modeIsPremium(m); });
    Array.prototype.forEach.call(modesDialog.querySelectorAll("[data-mode-tag]"), function (tag) {
      var mode = tag.getAttribute("data-mode-tag");
      var premium = locked.indexOf(mode) !== -1;
      tag.hidden = !premium && unoffered.indexOf(mode) === -1;
      tag.textContent = tag.hidden ? "" : premium ? " Premium" : " Unavailable";
      tag.classList.toggle("is-unoffered", !tag.hidden && !premium);
    });
    if (modesPlan) {
      modesPlan.textContent =
        (locked.length ? modeNamesOf(locked) + " reasoning is available with Kalillac Premium. " : "") +
        (unoffered.length ? modeNamesOf(unoffered) + " reasoning isn’t available right now. " : "");
    }
    if (modesExplore) modesExplore.hidden = !ACCOUNTS_OFFERED || !locked.length;
    if (typeof modesDialog.showModal === "function") modesDialog.showModal();
    else modesDialog.setAttribute("open", "");
  }

  function closeModesDialog() {
    if (!modesDialog || !modesDialog.open) return;
    if (typeof modesDialog.close === "function") modesDialog.close();
    else modesDialog.removeAttribute("open");
  }

  /* The note beside the picker: why a mode cannot be chosen, and Learn more. Clicking an unavailable mode
     shows it. So that the explanation never depends on reaching that mode (the arrow keys skip it), the note
     and its Learn more are in the page, in the tab order right after the picker, from the moment the server
     says a mode is unavailable: visually hidden until Learn more is focused, as a skip link is, so the
     picker looks the same until then. */
  function showModeNote(mode, quiet) {
    if (!modeNote) {
      modeNote = document.createElement("p");
      modeNote.className = "mode-note";
      modeNote.id = "mode-note";
      modeNote.setAttribute("role", "status");
      modeNoteText = document.createElement("span");
      modeNote.appendChild(modeNoteText);
      if (modesDialog) {
        modeNote.appendChild(document.createTextNode(" "));
        modeLearn = document.createElement("button");
        modeLearn.type = "button";
        modeLearn.className = "mode-learn";
        modeLearn.id = "mode-learn";
        modeLearn.setAttribute("aria-haspopup", "dialog");
        modeLearn.textContent = "Learn more";
        modeLearn.addEventListener("click", openModesDialog);
        modeLearn.addEventListener("focus", function () { modeNote.classList.remove("is-quiet"); });
        modeNote.appendChild(modeLearn);
        if (modesClose) modesClose.addEventListener("click", closeModesDialog);
        modesDialog.addEventListener("close", function () { if (modeLearn && !modeNote.hidden) modeLearn.focus(); });
      }
      modePicker.parentNode.insertBefore(modeNote, modePicker.nextSibling);
    }
    noteMode = mode || null;
    modeNoteText.textContent = noteMode ? modeNoteFor(noteMode) : "";
    modeNote.hidden = !noteMode;
    modeNote.classList.toggle("is-quiet", !!noteMode && !!quiet);
  }

  // True when the answer was usable and applied; false (nothing changed) otherwise.
  function applyAllowedModes(data) {
    if (modesKnown) return true;
    if (!data || !Array.isArray(data.modes) || !data.modes.length) return false;
    var known = function (m) { return Object.prototype.hasOwnProperty.call(MODE_NAMES, m); };
    var allowed = data.modes.filter(known);
    if (!allowed.length) return false;
    modesKnown = true;
    releaseModes();
    showModeStatus("");
    premiumModes = Array.isArray(data.premium) ? data.premium.filter(known) : [];
    modeOptions().forEach(function (option) {
      var mode = option.getAttribute("data-mode");
      if (allowed.indexOf(mode) !== -1) return;
      unavailableModes.push(mode);
      option.setAttribute("aria-disabled", "true");
      option.classList.add("is-unavailable");
      var hint = document.createElement("span");
      hint.className = "sr-only";
      if (modeIsPremium(mode)) {
        option.title = MODE_NAMES[mode] + " reasoning is part of Kalillac Premium";
        option.insertAdjacentHTML("beforeend", MODE_LOCK);
        hint.textContent = ", available with Kalillac Premium";
      } else {
        // Not offered on this deployment, to any plan: no lock, and no word of Premium.
        option.title = MODE_NAMES[mode] + " reasoning isn’t available right now";
        hint.textContent = ", not available right now";
      }
      option.appendChild(hint);
    });
    allowedModes = allowed;
    fallbackMode = allowed.indexOf(data.default) !== -1 ? data.default : allowed[0];
    if (allowed.indexOf(reasoningMode) === -1) selectMode(fallbackMode, false);
    if (unavailableModes.length) showModeNote(unavailableModes[0], true);
    selectAccountMode();
    return true;
  }

  /* Phase 4C.3: the signed-in account's default reasoning, for a new conversation.
       * The picker starts with the saved mode when the server says this browser may use it now. A saved mode it may
         not use (its Premium plan ended) is never selected: the deployment's default is, and the note says why,
         visibly. An account with no saved mode, and a signed-out visitor, keep the selection as it is (as before).
       * It is applied when the page's modes are first known, and again whenever a genuinely new conversation starts:
         New conversation (after a failure, or in a Space), End & erase, leaving a Space, and a Space conversation
         created (or an empty one reused) for "new conversation". Opening an existing conversation changes nothing.
       * Choosing a mode in the picker applies to the conversation on screen only and never saves. Once a mode has
         been chosen in it, or a message sent in it, nothing the account answers changes the selection: a message
         keeps the mode it was sent with, and a later (or delayed) account answer never overrides the choice. Until
         then, a current answer for this same account brings its latest default (it may have changed elsewhere).
       * Only the account the latest answer named, and only while the page shows that account: never a visitor, and
         never another account's (a different account's answer replaces the page). */
  var allowedModes = [];        // The modes the server says this browser may use (once known).
  var fallbackMode = null;      // The deployment's default among them.
  var modeFollowsAccount = true;   // The conversation on screen is new, and no mode was chosen or message sent in it.

  function savedModePreference() {
    var who = expectedAccount();
    if (!accountPreferences || who === null || who === "anonymous" || accountPreferences.owner !== accountOwner) return null;
    return accountPreferences.reasoning_mode;
  }

  function selectAccountMode() {
    var preferred = savedModePreference();
    if (!modesKnown || !preferred) return;
    if (allowedModes.indexOf(preferred) !== -1) {
      selectMode(preferred, false);
      if (unavailableModes.length) showModeNote(unavailableModes[0], true);
    } else {
      selectMode(fallbackMode, false);
      if (unavailableModes.indexOf(preferred) !== -1) showModeNote(preferred, false);
    }
  }

  // A genuinely new conversation is on screen: it starts with the account's default.
  function conversationModeFromAccount() {
    modeFollowsAccount = true;
    selectAccountMode();
  }

  // The conversation on screen has its own mode now (chosen, sent with, or an existing conversation opened).
  function keepConversationMode() {
    modeFollowsAccount = false;
  }

  // A current account answer for the account on screen, while the new conversation still follows its default.
  function followAccountMode() {
    if (modeFollowsAccount && REASONING_OFFERED && modePicker) selectAccountMode();
  }

  var modesAskedIn = -1;         // The authentication generation the modes were last asked in.

  function askAllowedModes(attempt) {
    modesAskedIn = authGeneration;
    accountRequest("/api/chat/reasoning-modes", { method: "GET" }, "text").then(function (r) {
      return r.status === 200 ? parseJson(r.body) : null;
    }).then(applyAllowedModes, function () { return false; }).then(function (applied) {
      if (applied) return;
      showModeStatus(MODES_UNKNOWN);
      if (attempt < MODE_RETRY_DELAYS.length) {
        setTimeout(function () { askAllowedModes(attempt + 1); }, MODE_RETRY_DELAYS[attempt]);
      }
    });
  }

  if (REASONING_OFFERED && modePicker) {
    modePicker.hidden = false;
    holdModes();
    modeOptions().forEach(function (option, index, all) {
      option.addEventListener("click", function () {
        if (!modesKnown) {
          if (!modeStatus || modeStatus.hidden) showModeStatus(MODES_PENDING);
          return;
        }
        if (!modeAvailable(option)) {
          showModeNote(option.getAttribute("data-mode"), false);
          return;
        }
        selectMode(option.getAttribute("data-mode"), false);
        keepConversationMode();                              // Chosen for this conversation: kept.
        showModeNote(unavailableModes[0] || null, true);     // Out of sight again; still reachable by Tab.
      });
      option.addEventListener("keydown", function (event) {
        var step = event.key === "ArrowRight" || event.key === "ArrowDown" ? 1 :
                   event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 0;
        if (!step) return;
        event.preventDefault();
        // Arrow keys move among the modes this browser may use; an unavailable one is skipped.
        for (var hop = 1; hop < all.length; hop++) {
          var next = all[(index + step * hop + all.length * hop) % all.length];
          if (modeAvailable(next)) {
            selectMode(next.getAttribute("data-mode"), true);
            keepConversationMode();
            return;
          }
        }
      });
    });
    // On an accounts deployment, once the page knows whom it shows (the answer names that account).
    whenAccountKnown(function () { askAllowedModes(0); });
  }

  function uploadFile(file) {
    if (accountWithheld() || ATTACHED.length >= 5) return;
    if (file.size > MAX_UPLOAD_BYTES) {
      showAttachStatus(UPLOAD_REFUSALS.file_too_large);
      return;
    }
    showAttachStatus("");
    attachBtn.disabled = true;
    accountRequest("/api/files", {
      method: "POST",
      headers: {
        "Content-Type": "application/octet-stream",
        "X-Kalillac-Filename": encodeURIComponent(file.name)
      },
      body: file
    }, "text")
      .then(function (r) { return { ok: r.ok, data: parseJson(r.body) }; })
      .then(function (result) {
        var f = result.ok && result.data && result.data.file;
        if (f && typeof f.id === "string" && FILE_ID_RE.test(f.id)) {
          var entry = { id: f.id, filename: typeof f.filename === "string" ? f.filename : file.name, thumb: null };
          ATTACHED.push(entry);
          renderAttachments();
          input.focus();                    // Ready: the next step is the message.

          if (IMAGES_OFFERED && IMAGE_MEDIA[f.media_type]) loadThumb(entry);
          return;
        }
        var code = result.data && typeof result.data.error === "string" ? result.data.error : null;
        showAttachStatus(code && Object.prototype.hasOwnProperty.call(UPLOAD_REFUSALS, code)
          ? UPLOAD_REFUSALS[code] : UPLOAD_FAILED);
      }, function () { showAttachStatus(UPLOAD_FAILED); })
      .then(function () { attachBtn.disabled = false; });
  }

  // A deployment with files enabled marks the page (<html data-kalillac-files="on">). Without the mark
  // nothing here runs and no request is made, so every other visitor's page behaves exactly as before.
  var FILES_OFFERED = document.documentElement.getAttribute("data-kalillac-files") === "on";

  /* --- The file menu (the + in the composer) --------------------------------------------------------------
     One place to upload a file or choose a file to create. What it allows follows the server's answer for
     this browser, read once (GET /api/files): "ready" (can_add exactly true: a Premium account), "premium" (a
     signed-in account that may not add files), "sign-in" (no account). Without a clear answer the + stays
     hidden, as before. It works the same in a Space: a Space message carries its attachments and chosen format,
     and its answer's files are saved with the conversation. Choosing a format sends nothing: the next message
     goes with file_format, and the server routes it to the same file assistant a typed request for that file
     would reach. Every word is fixed copy. */
  var FILE_ACCESS = "unknown";
  var askFileAccess = null;      // Asks the server what this account may do with files (files deployments only).
  var fileAccessAskedIn = -1;    // The authentication generation it was last asked in.
  var FILE_FORMAT = null;      // The format chosen in the menu for the next message, or null.
  var FILE_FORMATS = {
    docx: { name: "Word document", placeholder: "Describe the Word document you want…" },
    xlsx: { name: "Excel spreadsheet", placeholder: "Describe the spreadsheet you want…" },
    pptx: { name: "PowerPoint presentation", placeholder: "Describe the presentation you want…" },
    pdf: { name: "PDF", placeholder: "Describe the PDF you want…" },
    md: { name: "Markdown file", placeholder: "Describe the Markdown file you want…" },
    csv: { name: "CSV file", placeholder: "Describe the CSV data you want…" }
  };
  var PREMIUM_HREF = "/account/premium";
  var SIGN_IN_HREF = "/account/sign-in?next=%2Fapp%2F";
  var FILE_MENU_NOTES = {
    premium: "Create documents and upload files with Kalillac Premium.",
    "sign-in": "Create documents and upload files with a Kalillac Premium account."
  };
  var DEFAULT_PLACEHOLDER = input.getAttribute("placeholder") || "";
  var fileMenuItems = fileMenu ? Array.prototype.slice.call(fileMenu.querySelectorAll(".file-menu-item")) : [];

  function fileMenuState() {
    return FILE_ACCESS;
  }

  // A link for the menu's note or a reply's notice. Opens in a new tab: leaving this page would end the
  // temporary conversation on it.
  function noticeLink(text, href) {
    var link = document.createElement("a");
    link.className = "file-notice-link";
    link.href = href;
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = text;
    return link;
  }

  function renderFileMenu() {
    if (!fileMenu) return;
    var state = fileMenuState();
    var note = document.getElementById("file-menu-note");
    var noteText = document.getElementById("file-menu-note-text");
    var noteActions = document.getElementById("file-menu-note-actions");
    while (noteActions.firstChild) noteActions.removeChild(noteActions.firstChild);
    note.hidden = state === "ready";
    noteText.textContent = FILE_MENU_NOTES[state] || "";
    if (state === "premium") {
      noteActions.appendChild(noticeLink("See what Premium includes", PREMIUM_HREF));
    } else if (state === "sign-in") {
      noteActions.appendChild(noticeLink("Sign in", SIGN_IN_HREF));
      noteActions.appendChild(noticeLink("About Premium", PREMIUM_HREF));
    }
    note.setAttribute("data-state", state);
    fileMenu.setAttribute("data-state", state);
    var uploadDesc = document.getElementById("file-menu-upload-desc");
    if (uploadDesc) {
      uploadDesc.textContent = (IMAGES_OFFERED ? "PDF, Office, text or images" : "PDF, Word, Excel, PowerPoint or text")
        + " · up to 10 MB";
    }
    fileMenuItems.forEach(function (item) {
      var locked = state !== "ready" || (item.getAttribute("data-action") === "upload" && ATTACHED.length >= 5);
      if (locked) item.setAttribute("aria-disabled", "true");
      else item.removeAttribute("aria-disabled");
      var format = item.getAttribute("data-format");
      item.setAttribute("aria-pressed", format && format === FILE_FORMAT ? "true" : "false");
    });
  }

  function fileMenuFocusables() {
    return Array.prototype.slice.call(fileMenu.querySelectorAll("a, button")).filter(function (el) {
      return !el.closest("[hidden]");
    });
  }

  function onFileMenuOutside(event) {
    if (!fileMenu || fileMenu.hidden) return;
    if (fileMenu.contains(event.target) || attachBtn.contains(event.target)) return;
    if (fileMenuBackdrop && event.target === fileMenuBackdrop) return;    // Its own click closes it (focus to the +).
    closeFileMenu(false);
  }

  /* On a phone (Phase 5) the menu is a bottom sheet: the full width of the screen, over a dimmed page, with its own
     Close. It is never taller than what is visible (the keyboard included): it starts above the keyboard, and it
     scrolls -- its only scrolling part -- when its actions do not fit. */
  var FILE_SHEET = typeof window.matchMedia === "function" ? window.matchMedia("(max-width: 720px)") : null;
  var fileSheetHead = fileMenu ? fileMenu.querySelector("#file-menu-sheet-head") : null;
  var fileMenuCloseBtn = fileMenu ? fileMenu.querySelector("#file-menu-close") : null;
  var fileMenuBackdrop = null;
  if (fileMenu) {
    fileMenuBackdrop = document.createElement("div");
    fileMenuBackdrop.className = "file-menu-backdrop";
    fileMenuBackdrop.hidden = true;
    fileMenu.parentNode.insertBefore(fileMenuBackdrop, fileMenu);
  }

  function placeFileSheet() {
    if (!fileMenu || fileMenu.hidden || !fileMenu.classList.contains("is-sheet")) return;
    var vv = window.visualViewport;
    var full = window.innerHeight || document.documentElement.clientHeight;
    var visible = vv ? vv.height : full;
    var below = vv ? Math.max(0, full - (vv.offsetTop + vv.height)) : 0;
    fileMenu.style.top = "auto";
    fileMenu.style.bottom = Math.round(below) + "px";
    fileMenu.style.maxHeight = Math.round(Math.max(160, Math.min(visible - 56, visible * 0.86))) + "px";
  }

  function openFileMenu() {
    if (!fileMenu || !fileMenu.hidden || accountWithheld()) return;
    renderFileMenu();
    var sheet = !!FILE_SHEET && FILE_SHEET.matches;
    fileMenu.classList.toggle("is-sheet", sheet);
    if (fileSheetHead) fileSheetHead.hidden = !sheet;
    if (fileMenuBackdrop) fileMenuBackdrop.hidden = !sheet;
    fileMenu.hidden = false;
    if (sheet) {
      fileMenu.style.left = "";
      placeFileSheet();
      fileMenu.scrollTop = 0;
      attachBtn.setAttribute("aria-expanded", "true");
      document.addEventListener("mousedown", onFileMenuOutside, true);
      document.addEventListener("touchstart", onFileMenuOutside, true);
      var firstAction = fileMenuState() === "ready" ? fileMenuItems[0] : fileMenu.querySelector("#file-menu-note-actions a, " +
        "#file-menu-note-actions button");
      if (firstAction) firstAction.focus();
      return;
    }
    // Just above the composer's box, starting at the +, and always inside the composer's column.
    var form = fileMenu.parentNode.getBoundingClientRect();
    var box = document.getElementById("composer-shell").getBoundingClientRect();
    var plus = attachBtn.getBoundingClientRect();
    var width = fileMenu.offsetWidth;
    var left = Math.max(box.left - form.left, Math.min(plus.left - form.left - 8, box.right - form.left - width));
    fileMenu.style.left = Math.round(left) + "px";
    // Above the composer when the whole menu fits between it and the header; otherwise on whichever side has
    // more room (an empty workspace has the composer mid-screen, with more room below). Never over the header,
    // and never taller than its side: the menu scrolls instead, and its top (the note that says why its actions
    // are closed, when there is one) is always in view.
    var header = document.querySelector(".app-header");
    var roomAbove = box.top - (header ? header.getBoundingClientRect().bottom : 0) - 16;
    var roomBelow = (window.innerHeight || document.documentElement.clientHeight) - box.bottom - 16;
    fileMenu.style.maxHeight = "none";
    var below = fileMenu.scrollHeight > roomAbove && roomBelow > roomAbove;
    fileMenu.style.top = below ? Math.round(box.bottom - form.top + 8) + "px" : "auto";
    fileMenu.style.bottom = below ? "auto" : Math.round(form.bottom - box.top + 8) + "px";
    fileMenu.style.maxHeight = Math.round(Math.max(160, Math.min(520, below ? roomBelow : roomAbove))) + "px";
    fileMenu.scrollTop = 0;
    attachBtn.setAttribute("aria-expanded", "true");
    document.addEventListener("mousedown", onFileMenuOutside, true);
    document.addEventListener("touchstart", onFileMenuOutside, true);
    // The first thing to act on: the note's first action when the menu explains, else the first item.
    var first = fileMenuState() === "ready" ? fileMenuItems[0] : fileMenu.querySelector("#file-menu-note-actions a, " +
      "#file-menu-note-actions button");
    if (first) first.focus();
  }

  function closeFileMenu(returnFocus) {
    if (!fileMenu || fileMenu.hidden) return;
    fileMenu.hidden = true;
    fileMenu.classList.remove("is-sheet");
    if (fileSheetHead) fileSheetHead.hidden = true;
    if (fileMenuBackdrop) fileMenuBackdrop.hidden = true;
    attachBtn.setAttribute("aria-expanded", "false");
    document.removeEventListener("mousedown", onFileMenuOutside, true);
    document.removeEventListener("touchstart", onFileMenuOutside, true);
    if (returnFocus) attachBtn.focus();
  }

  function setFileFormat(format) {
    FILE_FORMAT = format && Object.prototype.hasOwnProperty.call(FILE_FORMATS, format) ? format : null;
    if (!fileFormatChip) return;
    var icon = document.getElementById("file-format-icon");
    while (icon.firstChild) icon.removeChild(icon.firstChild);
    if (FILE_FORMAT) {
      var source = fileMenu.querySelector('.file-menu-item[data-format="' + FILE_FORMAT + '"] .file-menu-icon');
      if (source) {
        icon.className = source.className.replace("file-menu-icon", "file-format-icon");
        icon.appendChild(source.firstElementChild.cloneNode(true));
      }
      document.getElementById("file-format-name").textContent = FILE_FORMATS[FILE_FORMAT].name;
      input.setAttribute("placeholder", FILE_FORMATS[FILE_FORMAT].placeholder);
    } else {
      document.getElementById("file-format-name").textContent = "";
      input.setAttribute("placeholder", DEFAULT_PLACEHOLDER);
    }
    fileFormatChip.hidden = !FILE_FORMAT;
  }

  /* Why a request for a file got an ordinary answer, beneath that answer: one fixed line for the code the
     server sent (X-Kalillac-File-Notice), with the way forward. Any other value shows nothing. */
  var FILE_NOTICES = {
    files_require_premium: "Downloadable files, like Word, Excel, PowerPoint and PDF, are part of Kalillac Premium.",
    files_require_sign_in: "Downloadable files, like Word, Excel, PowerPoint and PDF, come with a Kalillac Premium account."
  };

  function renderFileNotice(shell, code) {
    if (!code || !Object.prototype.hasOwnProperty.call(FILE_NOTICES, code)) return;
    var notice = document.createElement("p");
    notice.className = "file-notice";
    notice.setAttribute("data-notice", code);
    var text = document.createElement("span");
    text.textContent = FILE_NOTICES[code] + " ";
    notice.appendChild(text);
    if (code === "files_require_sign_in") {
      notice.appendChild(noticeLink("Sign in", SIGN_IN_HREF));
      notice.appendChild(document.createTextNode(" · "));
    }
    notice.appendChild(noticeLink(code === "files_require_premium" ? "See what Premium includes" : "About Premium",
                                  PREMIUM_HREF));
    shell.bubble.appendChild(notice);
  }

  function fileNoticeFrom(res) {
    try { return res && res.headers ? res.headers.get("X-Kalillac-File-Notice") : null; } catch (e) { return null; }
  }

  // Under the customer's message: the files it carried, by name only (as text, never markup).
  function markAttached(userRow, files) {
    if (!userRow || !files.length) return;
    var tag = document.createElement("p");
    tag.className = "msg-format";
    tag.textContent = (files.length === 1 ? "Attached: " : "Attached files: ") +
      files.map(function (f) { return f.filename; }).join(", ");
    userRow.appendChild(tag);
  }

  // Under the customer's message: the file they asked to be created (from the menu), as fixed text.
  function markFileFormat(userRow, format) {
    if (!userRow || !format || !Object.prototype.hasOwnProperty.call(FILE_FORMATS, format)) return;
    var tag = document.createElement("p");
    tag.className = "msg-format";
    tag.textContent = "Create a " + FILE_FORMATS[format].name;
    userRow.appendChild(tag);
  }

  if (FILES_OFFERED && attachBtn && attachInput && attachmentList) {
    attachBtn.addEventListener("click", function () {
      if (fileMenu && fileMenu.hidden) openFileMenu();
      else closeFileMenu(true);
    });
    attachInput.addEventListener("change", function () {
      if (attachInput.files && attachInput.files[0]) uploadFile(attachInput.files[0]);
      attachInput.value = "";
    });
    if (fileMenu) {
      fileMenuItems.forEach(function (item) {
        item.addEventListener("click", function () {
          if (item.getAttribute("aria-disabled") === "true") {
            // Not available here: the note above says why and what to do; its first action takes focus.
            var action = fileMenu.querySelector("#file-menu-note-actions a, #file-menu-note-actions button");
            if (action) action.focus();
            return;
          }
          var format = item.getAttribute("data-format");
          closeFileMenu(false);
          if (format) {
            setFileFormat(format);
            input.focus();
          } else {
            attachInput.click();
          }
        });
      });
      fileMenu.addEventListener("keydown", function (event) {
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          closeFileMenu(true);
          return;
        }
        var step = event.key === "ArrowDown" ? 1 : event.key === "ArrowUp" ? -1 : 0;
        if (!step && event.key !== "Home" && event.key !== "End") return;
        var all = fileMenuFocusables();
        if (!all.length) return;
        event.preventDefault();
        var at = all.indexOf(document.activeElement);
        var next = event.key === "Home" ? 0 : event.key === "End" ? all.length - 1
          : (at + step + all.length) % all.length;
        all[next].focus();
      });
      fileMenu.addEventListener("focusout", function (event) {
        var to = event.relatedTarget;
        if (to && (fileMenu.contains(to) || to === attachBtn || to === fileMenuBackdrop)) return;
        if (to) closeFileMenu(false);
      });
      if (fileMenuCloseBtn) fileMenuCloseBtn.addEventListener("click", function () { closeFileMenu(true); });
      if (fileMenuBackdrop) fileMenuBackdrop.addEventListener("click", function () { closeFileMenu(true); });
      if (window.visualViewport) {
        window.visualViewport.addEventListener("resize", placeFileSheet);
        window.visualViewport.addEventListener("scroll", placeFileSheet);
      }
      // Crossing between phone and wider layouts closes it: it opens again in the layout that fits.
      if (FILE_SHEET) {
        var onSheetChange = function () { closeFileMenu(false); };
        if (typeof FILE_SHEET.addEventListener === "function") FILE_SHEET.addEventListener("change", onSheetChange);
        else if (typeof FILE_SHEET.addListener === "function") FILE_SHEET.addListener(onSheetChange);
      }
      var removeFormat = document.getElementById("file-format-remove");
      if (removeFormat) removeFormat.addEventListener("click", function () {
        setFileFormat(null);
        input.focus();
      });
    }
    // What the menu offers follows the server: a Premium account (can_add exactly true) may use files; any
    // other signed-in account sees that files are part of Premium; a browser with no account is told it
    // needs one. Anything else (a failure, an unexpected answer) keeps the + hidden, as before.
    askFileAccess = function () {
      fileAccessAskedIn = authGeneration;
      accountRequest("/api/files", { method: "GET" }, "text").then(function (r) {
        if (r.status === 401) return { signedOut: true };
        if (r.status !== 200) return null;
        return parseJson(r.body);
      }).then(function (body) {
        if (!body) return;
        if (body.signedOut === true) FILE_ACCESS = "sign-in";
        else if (body.can_add === true) FILE_ACCESS = "ready";
        else if (body.can_add === false) FILE_ACCESS = "premium";
        else return;
        attachBtn.hidden = false;
        attachBtn.setAttribute("data-access", FILE_ACCESS);
      }, function () {});
    };
    whenAccountKnown(askFileAccess);   // Once the page knows whom it shows (accounts deployments).
  }

  /* Render the reply and its actions first; only a fully rendered answer
     becomes a completed turn. */
  /* Exact-edit confirmations (files): when the file assistant holds back an edit because a total would
     no longer add up, the reply carries single-use confirmation ids the server issued for exactly that
     edit. The customer may confirm one here; it goes with one fixed message and the file, and the server
     applies the edit only if it is exactly the one confirmed. */
  var CONFIRM_TEXT = "Apply that edit exactly as I asked.";
  var pendingConfirmation = null;   // {id, fileId}, taken by the next request only

  function confirmationsFrom(data) {
    if (!data || !Array.isArray(data.confirmations)) return [];
    return data.confirmations.filter(function (c) {
      return c && typeof c.id === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(c.id) &&
        typeof c.file_id === "string" && FILE_ID_RE.test(c.file_id);
    }).slice(0, 4);
  }

  function renderConfirmations(shell, confirmations) {
    if (!confirmations || !confirmations.length) return;
    var box = document.createElement("div");
    box.className = "edit-confirm";
    var note = document.createElement("p");
    note.textContent = "This edit was held back because a total would no longer add up.";
    box.appendChild(note);
    confirmations.forEach(function (c) {
      var button = document.createElement("button");
      button.type = "button";
      button.className = "edit-confirm-btn";
      button.textContent = "Apply exactly as asked";
      button.addEventListener("click", function () {
        if (inFlight || limitHeld || !hasAuthority()) return;
        Array.prototype.forEach.call(box.querySelectorAll("button"), function (b) { b.disabled = true; });
        pendingConfirmation = { id: c.id, fileId: c.file_id };
        sendFixed(CONFIRM_TEXT);
      });
      box.appendChild(button);
    });
    shell.bubble.appendChild(box);
  }

  function completeExchange(exchange, reply, sessionId, sourceList, files, confirmations) {
    var index = TURNS.length;

    try {
      renderAssistantText(exchange.shell, reply, sourceList);
      renderFiles(exchange.shell, files || []);
      renderConfirmations(exchange.shell, confirmations);
      if (exchange.fileIds && exchange.fileIds.length) {
        clearAttached();
      }
      // The format chosen for this message has been used: the next message is an ordinary one again.
      if (exchange.fileFormat && FILE_FORMAT === exchange.fileFormat) setFileFormat(null);
      clearActions(exchange.shell);
      addActions(exchange.shell, index);
    } catch (e) {
      failExchange(exchange, OUTCOME_INCOMPLETE);
      return;
    }

    if (typeof sessionId === "string" && sessionId) SESSION_ID = sessionId;

    TURNS.push({
      user: exchange.text,
      assistant: reply,
      userRow: exchange.userRow,
      row: exchange.shell.row,
      fileFormat: exchange.fileFormat || null
    });

    if (failedExchange === exchange) failedExchange = null;
    scrollToBottom();
  }

  function handleResponse(exchange, res) {
    return res.text().then(function (body) {
      if (exchange.epoch !== conversationEpoch) return;   // erased meanwhile
      var data = parseJson(body);

      var lost = accountLostAnswer(res.status, data, exchange.expected);
      if (lost && exchange.authAsked === authGeneration && exchange.accountQuestion === accountAsked) {
        // Not this page's account any more (another account, or signed out elsewhere): the message is stopped, never
        // re-sent. (A refusal overtaken by a newer account question only fails, below: that question's answer decides.)
        accountChanged();
        return;
      }
      if (!res.ok) {
        failExchange(exchange, lost ? ERROR_OUTCOMES.account_changed : outcomeForResponse(res.status, data));
        return;
      }

      // A 2xx that also carries an error code is ambiguous, not a reply.
      if (data && typeof data.error === "string") {
        failExchange(exchange, OUTCOME_INCOMPLETE);
        return;
      }

      var reply = data && typeof data.reply === "string" ? data.reply : "";

      if (!reply.trim()) {
        failExchange(exchange, OUTCOME_INCOMPLETE);
        return;
      }

      completeExchange(exchange, reply, data.session_id, sourceListMeta(data), filesFrom(data),
                       FILES_OFFERED ? confirmationsFrom(data) : []);
      if (FILES_OFFERED && exchange.outcome === null) renderFileNotice(exchange.shell, fileNoticeFrom(res));
    }, function (err) {
      if (exchange.epoch !== conversationEpoch) return;   // erased meanwhile
      // The response arrived but its body could not be read.
      failExchange(exchange, isAbort(err) ? OUTCOME_STOPPED : OUTCOME_INCOMPLETE);
    });
  }

  function requestReply(exchange) {
    if (!hasAuthority()) return Promise.resolve();   // never a request without authority
    if (accountWithheld()) return Promise.resolve(); // nor while the signed-in account is being confirmed
    if (spaceDestinationGone()) return Promise.resolve();   // nor to a conversation deleted (GONE)
    if (SPACE) return requestSpaceReply(exchange);
    exchange.epoch = conversationEpoch;
    activeExchange = exchange;
    setBusy(true);
    clearActions(exchange.shell);
    setThinking(exchange.shell);

    controller = new AbortController();

    var payload = {
      message: exchange.text,
      history: exchange.history,
      session_id: SESSION_ID
    };
    // A confirmation belongs to the exchange it was given for; a retry of that exchange keeps it.
    if (exchange.confirmation === undefined) {
      exchange.confirmation = pendingConfirmation;
      pendingConfirmation = null;
    }
    // Attachments go with this message; they are cleared once its reply is shown.
    exchange.fileIds = ATTACHED.map(function (f) { return f.id; });
    if (exchange.confirmation) {
      if (exchange.fileIds.indexOf(exchange.confirmation.fileId) === -1) {
        exchange.fileIds.push(exchange.confirmation.fileId);
      }
      payload.file_confirmations = [exchange.confirmation.id];
    }
    if (exchange.fileIds.length) payload.file_ids = exchange.fileIds;
    // A format chosen in the file menu goes with the message it was chosen for (and its retries).
    if (exchange.fileFormat) payload.file_format = exchange.fileFormat;
    if (reasoningMode) payload.reasoning_mode = reasoningMode;
    // Phase 4C.3: the account's response length (Concise or Detailed; nothing for Standard or a visitor).
    var lengthPreference = responseLengthToSend();
    if (lengthPreference) payload.response_length = lengthPreference;

    // Same-origin: the frontend is served at /app/ and the API at /api/, so no
    // CORS is involved. fetch's default credentials mode ("same-origin") lets
    // the browser attach same-origin cookies (the server's HttpOnly daily
    // allowance cookie, when that feature is on); this script never reads or
    // writes cookies.
    // The account (or "anonymous") this message is for: the server refuses it for any other (accountChanged).
    exchange.authAsked = authGeneration;
    exchange.accountQuestion = accountAsked;
    exchange.expected = expectedAccount();        // Named in the request just below (same value).
    return fetch("/api/chat", {
      method: "POST",
      headers: boundHeaders({ "Content-Type": "application/json" }, expectedAccount()),
      body: JSON.stringify(payload),
      signal: controller.signal
    })
      .then(function (res) {
        if (exchange.epoch !== conversationEpoch) return;   // erased meanwhile
        if (boundAccountRefused(res.status, exchange.expected) && exchange.authAsked === authGeneration &&
            exchange.accountQuestion === accountAsked) {
          // Signed out (or ended) elsewhere, decided by the status before the body: stopped, never re-sent.
          accountChanged();
          return;
        }
        return handleResponse(exchange, res);
      }, function (err) {
        if (exchange.epoch !== conversationEpoch) return;   // erased meanwhile
        /* No HTTP response was received. A user Stop is "Stopped."; only a
           genuine fetch rejection means the server could not be reached.
           NOTE: /api/chat is a non-streaming provider call, so aborting the
           browser request does not guarantee the upstream model computation
           stops at that instant; the server may still finish generating and
           discard the result. */
        failExchange(exchange, isAbort(err) ? OUTCOME_STOPPED : OUTCOME_UNREACHABLE);
      })
      .then(null, function () {
        if (exchange.epoch !== conversationEpoch) return;   // erased meanwhile
        // A failure after the response arrived (processing or rendering).
        failExchange(exchange, OUTCOME_INCOMPLETE);
      })
      .then(function () {
        // After End & erase this request no longer owns the controls.
        if (exchange.epoch !== conversationEpoch) return;
        controller = null;
        setBusy(false);
        autoGrow();
      });
  }

  /* Remove the failed exchange's rows; it never entered TURNS. */
  function discardFailedExchange() {
    if (!failedExchange) return;

    var rows = [failedExchange.userRow, failedExchange.shell.row];
    for (var i = 0; i < rows.length; i++) {
      if (rows[i] && rows[i].parentNode) rows[i].parentNode.removeChild(rows[i]);
    }

    failedExchange = null;
  }

  // ---- send ----------------------------------------------------------------
  function send() {
    if (!hasAuthority()) return;     // before anything in the page changes
    sendText(input.value.trim(), false);
  }

  /* A message the page sends for the customer (a confirmation): the composer and its draft are left
     exactly as they are. Like every way into a request, it refuses without the send authority. */
  function sendFixed(text) {
    if (!hasAuthority()) {
      pendingConfirmation = null;
      return;
    }
    sendText(text, true);
  }

  function sendText(text, fixed) {
    if (accountWithheld()) {           // Nothing is sent while the signed-in account is being confirmed.
      if (fixed) pendingConfirmation = null;
      return;
    }
    if (spaceDestinationGone()) {      // Nor to a deleted conversation: the draft stays in the box, unsent anywhere.
      if (fixed) pendingConfirmation = null;
      leaveGoneConversation();
      return;
    }
    if (fixed && (inFlight || limitHeld || creationHolds())) pendingConfirmation = null;   // Never left for a later message.
    // Paused by the daily limit: Enter, Send and touch all end here. So do they while a new Space conversation is
    // being created: the message would otherwise go to the conversation it replaces. The draft stays in the box.
    if (!text || inFlight || limitHeld || creationHolds()) return;

    // A conversation chosen in My Spaces and still opening is dropped: this message belongs to the one on screen.
    abandonTransition();
    // A deliberate new message replaces any failed exchange still on screen.
    discardFailedExchange();
    dismissSettledEraseReceipt();
    hideHandoffNotice();

    // Snapshot history BEFORE this turn: prior completed exchanges only.
    var history = buildHistory();

    var userRow = addUserMessage(text);
    if (!fixed) {
      input.value = "";
      autoGrow();
      syncSendEnabled();
    }
    // A format chosen in the file menu belongs to the customer's own next message (not a fixed one).
    var fileFormat = !fixed ? FILE_FORMAT : null;
    markFileFormat(userRow, fileFormat);
    if (SPACE && ATTACHED.length) markAttached(userRow, ATTACHED);

    stickToBottom = true;
    var shell = addAssistantShell();
    var exchange = newExchange(text, history, userRow, shell);
    exchange.fileFormat = fileFormat;
    keepConversationMode();            // Begun: no later account answer changes the mode this conversation uses.
    requestReply(exchange).then(focusComposer);
  }

  /* Retry a failed or stopped exchange: the same text, the same pre-send
     history and the same rows. Nothing new is added to the thread. */
  function retryExchange(exchange) {
    if (!hasAuthority()) return;
    if (spaceDestinationGone()) { leaveGoneConversation(); return; }     // Deleted: never retried there.
    if (inFlight || limitHeld || creationHolds() || failedExchange !== exchange) return;
    abandonTransition();               // As for a new message: a choice still opening in My Spaces is dropped.

    /* Ownership is not renewed here: the exchange may restore its text again
       only if this reclaim emptied the composer itself, which leaves the
       revision unchanged. A user edit since the restore -- including clearing
       the composer -- has advanced the revision and is kept. */
    reclaimDraft(exchange);

    stickToBottom = true;
    requestReply(exchange).then(focusComposer);
  }

  /* Retry regenerates the answer for TURN index i.
     Everything from turn i onward is removed from BOTH the DOM and TURNS, then
     the original user message is resent with the history that preceded it. The
     user message is not re-appended to the DOM, so it is never duplicated, and
     buildHistory() stays exactly in step with what is on screen. */
  function retryTurn(index) {
    if (!hasAuthority()) return;
    if (spaceDestinationGone()) { leaveGoneConversation(); return; }     // Deleted: never regenerated there.
    if (inFlight || limitHeld || creationHolds()) return;
    var turn = TURNS[index];
    if (!turn || !turn.userRow) return;

    /* Retry may target any completed answer. Keep the selected user message,
       remove everything after it (selected answer, later turns, and any later
       stopped/error rows), then rebuild history from completed prior turns. */
    var node = turn.userRow.nextSibling;
    while (node) {
      var next = node.nextSibling;
      thread.removeChild(node);
      node = next;
    }

    TURNS.length = index;
    failedExchange = null;

    var history = buildHistory();
    stickToBottom = true;
    var shell = addAssistantShell();
    var exchange = newExchange(turn.user, history, turn.userRow, shell);
    exchange.fileFormat = turn.fileFormat || null;     // Regenerated as the same kind of file it asked for.
    requestReply(exchange).then(focusComposer);
  }

  /* Start a new conversation in place: forget every completed turn and the
     server session, remove all rendered messages and show the empty state
     again. The composer draft is kept. No request is sent; the next message
     starts a new server session because no session id is sent. */
  function startNewConversation() {
    if (inFlight) return false;

    TURNS.length = 0;
    SESSION_ID = null;
    failedExchange = null;
    controller = null;

    while (thread.firstChild) {
      thread.removeChild(thread.firstChild);
    }
    showEmptyState();

    stickToBottom = true;
    setBusy(false);
    autoGrow();
    syncSendEnabled();
    input.focus();
    return true;
  }

  // New conversation (the recovery action): a new temporary conversation, with the account's default reasoning.
  function newTemporaryConversation() {
    if (startNewConversation()) conversationModeFromAccount();
  }

  function stop() {
    if (controller) {
      try { controller.abort(); } catch (e) { /* already settled */ }
    }
  }

  // ---- Spaces (saved conversations) ------------------------------------------------
  /* A deployment with Spaces on marks the page (<html data-kalillac-spaces="on">). Only then does
     the page ask, once, whether this browser's account may use Spaces (GET /api/spaces); only if it
     may is the Spaces button shown. Without the mark nothing here runs and nothing is asked.

     A conversation opened from a Space is saved to the account. While one is open: the bar above the
     thread says so and the "Temporary session" status is hidden (it would be untrue); End & erase,
     which is for the temporary session, is hidden; files work as in the chat (a Space message carries its
     attachments and chosen format; the files of its answer are saved with the conversation and shown again
     when it is opened); a reasoning mode, when offered, goes with the message. Each message is sent to that
     conversation with an idempotency key; a
     retry of a failed or stopped send reuses it, so the server can never save the same message
     twice. Leaving returns to a new temporary conversation. Names and messages from the server are
     only ever set as text, or rendered through the same sanitizer as any reply. */
  var SPACES_OFFERED = document.documentElement.getAttribute("data-kalillac-spaces") === "on";
  var SPACE = null;            // {space: {id, name}, conversation: {id, title}, restore} while one is open
  var SPACE_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
  var SPACE_NAME_MAX = 80;
  var SPACE_TITLE_MAX = 120;
  var SPACE_PAGE_MAX = 50;
  var SPACE_MESSAGES_MAX = 100;
  var COPY_SPACES_FAILED = "Kalillac couldn't load your Spaces. Please try again.";
  var COPY_SPACES_CREATE_FAILED = "Kalillac couldn't create that. Please check the name and try again.";
  // A new conversation whose creation this page cannot confirm either way (no answer, or an answer it cannot read).
  var COPY_SPACES_CREATE_UNCERTAIN = "Kalillac couldn't confirm that the new conversation was created. " +
    "Check this Space's conversations before you create another.";
  var COPY_CREATING_CONVERSATION = "Creating conversation…";
  var COPY_SPACES_EMPTY = "Create your first Space: give it a name below.";
  var COPY_CONVERSATIONS_EMPTY = "No conversations yet. Choose New conversation to start one.";
  var spacesBtn = null;
  var spacesTemplate = document.getElementById("spaces-button-template");
  var spacesDialog = document.getElementById("spaces-dialog");
  var spacesTitle = document.getElementById("spaces-dialog-title");
  var spacesStatus = document.getElementById("spaces-status");
  var spacesList = document.getElementById("spaces-list");
  var spacesNew = document.getElementById("spaces-new");
  var spacesNewName = document.getElementById("spaces-new-name");
  var spacesNewLabel = document.getElementById("spaces-new-label");
  var spacesNewSubmit = document.getElementById("spaces-new-submit");
  var spacesHint = document.getElementById("spaces-dialog-hint");
  var spacesBack = document.getElementById("spaces-back");
  var spacesClose = document.getElementById("spaces-close");
  var spaceBar = document.getElementById("space-bar");
  var spaceBarName = document.getElementById("space-bar-name");
  var spaceBarTitle = document.getElementById("space-bar-title");
  var spaceBarLabel = spaceBar ? spaceBar.querySelector(".space-bar-label") : null;   // Its tooltip: the full names.
  var spaceBarRest = document.getElementById("space-bar-rest");   // The separator and the conversation's title.
  var spaceBarSpace = document.getElementById("space-bar-space");  // The Space's name: opens that Space.
  var spaceLeave = document.getElementById("space-leave");
  var spaceConversations = document.getElementById("space-conversations");
  var spaceNew = document.getElementById("space-new");
  var sessionStatus = document.getElementById("session-status");
  var spacesView = null;       // {kind: "spaces"} or {kind: "space", space}; replaced on every change
  var askSpacesAccess = null;  // The Spaces question asked on load (a Spaces deployment only).
  var spacesAskedIn = -1;      // The authentication generation it was last asked in,
  var spacesAnswered = false;  // and whether an answer to it has arrived.
  var spacesPanel = document.getElementById("spaces-dialog-panel");
  var spacesSearch = document.getElementById("spaces-search");
  var spacesSearchInput = document.getElementById("spaces-search-input");
  var spacesManageGroup = document.getElementById("spaces-manage-group");
  var spacesListHead = document.getElementById("spaces-list-head");
  var spacesEditToggle = document.getElementById("spaces-edit-toggle");
  var spacesNewHeading = document.getElementById("spaces-new-heading");
  var SPACES_SEARCH_FROM = 5;  // The search is offered once an account has this many Spaces.
  var SPACES_PAGES_MAX = 4;    // Pages of 50 read for the list; an account holds at most 50 Spaces (one page).
  var CURSOR_RE = /^[A-Za-z0-9_-]{1,512}$/;   // The server's opaque paging cursor (base64url).

  /* The open conversation's save status, in the Space bar. Nothing is saved by hand: the server stores each
     exchange when its answer is complete. The bar says "saved" only for what the server has confirmed: the
     messages it returned when the conversation was opened, or an exchange whose stored rows came back with
     a 200. A refusal the server names stores nothing, so it reads as not saved. Anything this page cannot
     know (a stopped or lost request, an unreadable or unexpected answer) reads as not confirmed; Retry
     settles it, and the message's key means it is never saved twice. */
  var spaceSave = document.getElementById("space-save");
  var spaceSaveText = document.getElementById("space-save-text");
  var SAVE_STATES = {
    auto: { text: "Saves automatically",
            title: "Each exchange is saved to your account as soon as Kalillac answers. There is nothing to save by hand." },
    working: { text: "Generating…",
               title: "Kalillac is answering. The exchange is saved when the answer is complete." },
    creating: { text: "Creating conversation…",
                title: "Kalillac is creating a new conversation in this Space. You can send once it opens." },
    saved: { text: "Saved to your account",
             title: "Every message shown here is saved to your account." },
    unsaved: { text: "Last message not saved",
               title: "Your last message wasn’t saved. Earlier messages are still saved to your account." },
    unknown: { text: "Save not confirmed",
               title: "Kalillac couldn’t confirm that your last message was saved. Retry to check: a message is never saved twice." }
  };

  // The Space bar's names (the Space, then the conversation), always as the open conversation has them now.
  function showSpaceBarNames() {
    if (!spaceBarName || !spaceBarTitle) return;
    var open = SPACE;
    spaceBarName.textContent = open ? open.space.name : "";
    spaceBarTitle.textContent = open && open.conversation.title ? open.conversation.title : "";
    if (spaceBarRest) spaceBarRest.hidden = !spaceBarTitle.textContent;
    var spoken = document.getElementById("space-bar-sep-text");
    if (spoken) spoken.textContent = spaceBarTitle.textContent ? ", conversation: " : "";
    if (spaceBarLabel) {
      spaceBarLabel.title = open ? spaceBarName.textContent +
        (spaceBarTitle.textContent ? " · " + spaceBarTitle.textContent : "") : "";
    }
  }

  function setSaveState(state) {
    if (!spaceSave || !spaceSaveText || !Object.prototype.hasOwnProperty.call(SAVE_STATES, state)) return;
    // Nothing is claimed for a deleted conversation still on screen (a late answer there never says Saved): it is left
    // as soon as nothing holds it (leaveGoneConversation), which shows the new conversation's own state.
    if (state !== "auto" && spaceDestinationGone()) return;
    spaceSave.setAttribute("data-state", state);
    spaceSaveText.textContent = SAVE_STATES[state].text;
    spaceSave.title = SAVE_STATES[state].title;
  }

  // A 200 that carries both stored rows of the exchange, each with the server's id: confirmed as saved.
  function exchangeStored(data) {
    var user = data && data.user_message;
    var reply = data && data.assistant_message;
    return !!user && !!reply && SPACE_ID_RE.test(user.id) && SPACE_ID_RE.test(reply.id);
  }

  /* Whether an error answer establishes that this attempt stored nothing.

     It does when the server refused the request, under a fixed code, before or instead of the save: every
     4xx refusal is raised before the save's commit and rolls it back (404 and idempotency_conflict are left
     out: they speak of what exists, not of this attempt), and so are the three 5xx codes below, which mean
     no answer was produced or the time ran out before the commit.

     It does not for anything else. In particular 503 database_unavailable is what a database failure during
     the save answers, whether the commit failed or completed with its acknowledgement lost: the exchange
     may be durably stored. An unknown or missing code is treated the same way. */
  var NOT_SAVED_5XX = { model_provider_unavailable: true, service_unavailable: true, request_timeout: true };

  function refusedBeforeSaving(status, data) {
    var code = data && typeof data.error === "string" ? data.error : null;
    if (!code) return false;
    if (status >= 400 && status < 500) return status !== 404 && code !== "idempotency_conflict";
    return status >= 500 && NOT_SAVED_5XX[code] === true;
  }

  /* The status after an attempt that did not end in a confirmed save. Once any attempt of a message has an
     unknown outcome (stopped, lost, an ambiguous answer), a later refusal of its retry settles nothing: the
     earlier attempt may still be running, or may have saved (a retry answered 409 conversation_busy is
     exactly that). It stays "not confirmed" until the same key returns the stored exchange. */
  function unconfirmedSaveState(exchange, status, data) {
    if (!exchange.saveUnknown && status !== null && refusedBeforeSaving(status, data)) return "unsaved";
    exchange.saveUnknown = true;
    return "unknown";
  }

  function newRequestId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") return window.crypto.randomUUID();
    var b = new Uint8Array(16);
    window.crypto.getRandomValues(b);
    b[6] = (b[6] & 15) | 64;
    b[8] = (b[8] & 63) | 128;
    var h = Array.prototype.map.call(b, function (x) { return (x + 256).toString(16).slice(1); }).join("");
    return h.slice(0, 8) + "-" + h.slice(8, 12) + "-" + h.slice(12, 16) + "-" + h.slice(16, 20) + "-" + h.slice(20);
  }

  // priority "low": My Spaces' background reads of its list (fetch priority hints), never anything the customer waits on.
  // signal: aborts the request (a creation's bounded wait); settled: as for accountRequest.
  function spacesRequest(method, url, body, priority, signal, settled) {
    var init = { method: method };
    if (priority) init.priority = priority;
    if (signal) init.signal = signal;
    if (body !== undefined) {
      init.headers = { "Content-Type": "application/json" };
      init.body = JSON.stringify(body);
    }
    return accountRequest(url, init, "text", false, settled).then(function (r) {
      return { status: r.status, ok: r.ok, data: parseJson(r.body) };
    });
  }

  function validName(value, max) {
    return typeof value === "string" && value.length > 0 && value.length <= max;
  }

  function spaceUrl(spaceId, rest) {
    return "/api/spaces/" + spaceId + (rest || "");
  }

  // A failure (one of the fixed failure messages) is marked so it reads as a problem.
  function setSpacesStatus(text) {
    spacesStatus.textContent = text || "";
    var problem = text === COPY_SPACES_FAILED || text === COPY_SPACES_CREATE_FAILED || text === COPY_SPACES_CREATE_UNCERTAIN
      || text === COPY_SPACE_SAVE_FAILED || text === COPY_SPACE_CHANGED || text === COPY_SPACE_DELETE_UNCERTAIN
      || (typeof text === "string" && text.slice(-COPY_SPACES_FAILED.length - 1) === " " + COPY_SPACES_FAILED);
    if (problem) spacesStatus.setAttribute("data-tone", "problem");
    else spacesStatus.removeAttribute("data-tone");
  }

  function clearSpacesList() {
    while (spacesList.firstChild) spacesList.removeChild(spacesList.firstChild);
  }

  // Line icons for the Spaces controls: fixed markup only (never anything from the server).
  var SPACE_ICONS = {
    chevron: '<path d="m9 18 6-6-6-6"/>',
    folder: '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
    chat: '<path d="M7.9 20A9 9 0 1 0 4 16.1L2 22Z"/>',
    plus: '<path d="M5 12h14"/><path d="M12 5v14"/>',
    more: '<circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/>',
    manage: '<path d="M20 7h-9"/><path d="M14 17H5"/><circle cx="17" cy="17" r="3"/><circle cx="7" cy="7" r="3"/>'
  };

  var iconParser = document.createElement("span");

  function spaceIcon(name, className) {
    iconParser.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="' +
      (name === "more" ? "2.4" : "2") + '" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" ' +
      'focusable="false">' + (SPACE_ICONS[name] || "") + "</svg>";
    var svg = iconParser.firstChild;
    iconParser.removeChild(svg);
    if (className) svg.setAttribute("class", className);
    return svg;
  }

  function addSpacesItem(name, detail, onChoose, icon) {
    var item = document.createElement("li");
    var button = document.createElement("button");
    button.type = "button";
    button.className = "spaces-item";
    if (icon) button.appendChild(spaceIcon(icon, "spaces-item-icon"));
    var label = document.createElement("span");
    label.className = "spaces-item-name";
    label.textContent = name;
    button.appendChild(label);
    if (detail) {
      var extra = document.createElement("span");
      extra.className = "spaces-item-detail";
      extra.textContent = detail;
      button.appendChild(extra);
    }
    button.addEventListener("click", onChoose);
    item.appendChild(button);
    spacesList.appendChild(item);
    return button;
  }

  // The Space or conversation open on screen now: marked in the lists, so it is easy to find again.
  function markOpen(button) {
    button.classList.add("is-open");
    button.setAttribute("aria-current", "true");
    var badge = document.createElement("span");
    badge.className = "spaces-item-open";
    badge.textContent = "Open now";
    button.insertBefore(badge, button.querySelector(".spaces-item-detail"));
  }

  function countLabel(count, one, many) {
    if (typeof count !== "number" || count < 0 || Math.floor(count) !== count) return "";
    return count + " " + (count === 1 ? one : many);
  }

  /* What the dialog is doing, for its layout: "list" (every Space), "space" (one Space's conversations),
     "space-edit" (renaming the Space, its instructions, or confirming its deletion: the conversation list and
     the new-conversation field step aside) and "conversations-edit" (renaming or deleting conversations). */
  function setSpacesMode(mode) {
    if (spacesPanel) {
      spacesPanel.setAttribute("data-mode", mode);
      spacesPanel.setAttribute("data-empty", "false");     // Set again by the list once it knows.
    }
    holdSpacesHeight(false);
  }

  /* While a search narrows the list, the dialog keeps the height it had, so the search field does not move
     under the customer's hands; the hold ends when the search is cleared or the view changes. */
  function holdSpacesHeight(hold) {
    if (!hold) spacesDialog.style.height = "";
    else if (!spacesDialog.style.height) spacesDialog.style.height = spacesDialog.offsetHeight + "px";
  }

  /* Moving between the list of Spaces and one Space redraws the dialog, and the control that was focused
     is gone or hidden: focus goes to the dialog's title (which names where the customer now is), never to
     a text field, so a phone's keyboard does not open over the list. */
  function focusSpacesTitle() {
    if (spacesDialog.open && spacesTitle && typeof spacesTitle.focus === "function") spacesTitle.focus();
  }

  /* Every Space of the account, most recently active first (the server's order: a Space's updated_at moves
     with each new conversation and saved exchange). A page holds 50 and an account at most 50 Spaces, so
     the first page is all of them; any cursor the server still returns is followed, so the list, and the
     search over it, is never a silent part of the whole. */
  function loadSpaces(view, cursor, found, pages) {
    return spacesRequest("GET", "/api/spaces?limit=" + SPACE_PAGE_MAX + (cursor ? "&cursor=" + cursor : ""), undefined,
                         view.priority)
      .then(function (r) {
        if (r.status !== 200 || !r.data || !Array.isArray(r.data.spaces)) return null;
        r.data.spaces.forEach(function (space) {
          if (!space || !SPACE_ID_RE.test(space.id) || !validName(space.name, SPACE_NAME_MAX)) return;
          found.push({ id: space.id, name: space.name, conversation_count: space.conversation_count });
        });
        var next = r.data.next_cursor;
        if (typeof next !== "string" || !CURSOR_RE.test(next)) return found;
        if (pages + 1 >= SPACES_PAGES_MAX) {
          view.partial = true;            // More than the page can show: no search over a part.
          return found;
        }
        return loadSpaces(view, next, found, pages + 1);
      });
  }

  function spacesQuery() {
    return spacesSearch && !spacesSearch.hidden && spacesSearchInput ? spacesSearchInput.value.trim() : "";
  }

  // The loaded Spaces, filtered by the search (a case-insensitive match anywhere in the name). No request.
  function renderSpaces(view) {
    if (spacesView !== view || !view.spaces) return;
    var query = spacesQuery();
    var needle = query.toLowerCase();
    holdSpacesHeight(!!needle);
    clearSpacesList();
    var shown = 0;
    view.spaces.forEach(function (space) {
      if (needle && space.name.toLowerCase().indexOf(needle) === -1) return;
      shown += 1;
      var item = addSpacesItem(space.name, countLabel(space.conversation_count, "conversation", "conversations"),
        function () { showSpace({ id: space.id, name: space.name }); }, "folder");
      if (SPACE && SPACE.space.id === space.id) markOpen(item);
    });
    // No Spaces yet: the create field is the one thing to do, so the dialog marks it (CSS) as the main action.
    if (spacesPanel) spacesPanel.setAttribute("data-empty", view.spaces.length ? "false" : "true");
    if (!view.spaces.length) setSpacesStatus(COPY_SPACES_EMPTY);
    else if (!shown) setSpacesStatus("No Spaces match “" + query + "”. Clear the search to see all your Spaces.");
    else setSpacesStatus("");
  }

  /* The Space page's parts (Phase 5 navigation): the back button, the Space's options menu and the two tabs are shown
     only in a Space; the new-conversation button sits above its conversations; in the list, the create field is in
     the dialog's foot, where it always was. */
  var spacesFoot = spacesDialog ? spacesDialog.querySelector(".spaces-dialog-foot") : null;
  var spacesFootActions = spacesDialog ? spacesDialog.querySelector(".spaces-dialog-actions") : null;
  var spacesNewSlot = document.getElementById("spaces-new-slot");
  var spacesTabs = document.getElementById("spaces-tabs");
  var spacesTabConversations = document.getElementById("spaces-tab-conversations");
  var spacesTabInstructions = document.getElementById("spaces-tab-instructions");
  var spacesBody = document.getElementById("spaces-dialog-body");
  var spaceMenuWrap = document.getElementById("spaces-space-menu-wrap");
  var spaceMenuBtn = document.getElementById("spaces-space-menu-btn");
  var spaceMenu = document.getElementById("spaces-space-menu");

  function placeSpacesNew(inSpace) {
    if (!spacesNew) return;
    if (inSpace && spacesNewSlot) spacesNewSlot.appendChild(spacesNew);
    else if (spacesFoot) spacesFoot.insertBefore(spacesNew, spacesFootActions);
    while (spacesNewSubmit.firstChild) spacesNewSubmit.removeChild(spacesNewSubmit.firstChild);
    if (inSpace) spacesNewSubmit.appendChild(spaceIcon("plus", "spaces-new-icon"));
    spacesNewSubmit.appendChild(document.createTextNode(inSpace ? "New conversation" : "Create"));
  }

  // Which tab of a Space is shown: "conversations", "instructions", or none (the list of Spaces).
  function selectSpacesTab(tab) {
    if (spacesTabs) spacesTabs.hidden = !tab;
    if (spaceMenuWrap) spaceMenuWrap.hidden = !tab;
    closeSpacesMenus();
    [[spacesTabConversations, "conversations"], [spacesTabInstructions, "instructions"]].forEach(function (pair) {
      if (!pair[0]) return;
      var on = pair[1] === tab;
      pair[0].setAttribute("aria-selected", on ? "true" : "false");
      pair[0].tabIndex = on || !tab ? 0 : -1;
    });
    if (spacesBody) {
      if (tab) {
        spacesBody.setAttribute("role", "tabpanel");
        spacesBody.setAttribute("aria-labelledby", tab === "instructions" ? "spaces-tab-instructions"
                                                                           : "spaces-tab-conversations");
      } else {
        spacesBody.removeAttribute("role");
        spacesBody.removeAttribute("aria-labelledby");
      }
    }
  }

  function showSpacesList() {
    var view = spacesView = { kind: "spaces" };
    spacesTitle.textContent = "My Spaces";
    spacesBack.hidden = true;
    hideManage();
    setSpacesMode("list");
    selectSpacesTab(null);
    placeSpacesNew(false);
    if (spacesListHead) spacesListHead.hidden = true;
    if (spacesNewHeading) spacesNewHeading.hidden = true;
    if (spacesSearch) spacesSearch.hidden = true;
    spacesNewLabel.textContent = "Name a new Space";
    spacesNewName.placeholder = "Name a new Space";
    spacesNewName.maxLength = SPACE_NAME_MAX;
    // The introduction or the search, whichever this account needs, is shown once its Spaces are known
    // (never one and then the other).
    spacesHint.hidden = true;
    clearSpacesList();
    focusSpacesTitle();
    setSpacesStatus("Loading…");
    return loadSpaces(view, null, [], 0).then(function (found) {
      if (spacesView !== view) return;
      if (!found) {
        spacesHint.hidden = false;
        setSpacesStatus(COPY_SPACES_FAILED);
        return;
      }
      view.spaces = found;
      if (spacesSearch) spacesSearch.hidden = !!view.partial || found.length < SPACES_SEARCH_FROM;
      // With a search to explain itself, the introduction steps aside and the list starts higher.
      spacesHint.hidden = !!spacesSearch && !spacesSearch.hidden;
      renderSpaces(view);
    }, function () {
      if (spacesView !== view) return;
      spacesHint.hidden = false;
      setSpacesStatus(COPY_SPACES_FAILED);
    });
  }

  // One page of the open Space's conversations, added to the view; the cursor for the next, if any. A conversation
  // this page has deleted is left out (a page read before its deletion was confirmed can still list it).
  function readConversations(view, r) {
    if (r.status !== 200 || !r.data || !Array.isArray(r.data.conversations)) return false;
    if (!view.conversations) view.conversations = [];
    r.data.conversations.forEach(function (c) {
      if (!c || !SPACE_ID_RE.test(c.id) || wasDeleted(c.id)) return;
      if (view.conversations.some(function (known) { return known.id === c.id; })) return;
      view.conversations.push({ id: c.id, title: validName(c.title, SPACE_TITLE_MAX) ? c.title : null,
                                message_count: c.message_count });
    });
    var next = r.data.next_cursor;
    view.nextCursor = typeof next === "string" && CURSOR_RE.test(next) ? next : null;
    return true;
  }

  function showSpace(space) {
    var view = spacesView = { kind: "space", space: space };
    spacesTitle.textContent = space.name;
    spacesBack.hidden = false;
    if (spacesSearch) spacesSearch.hidden = true;
    if (spacesListHead) spacesListHead.hidden = true;
    if (spacesNewHeading) spacesNewHeading.hidden = true;
    if (spacesEditToggle) spacesEditToggle.hidden = true;
    // New conversation: an optional title (left blank, the conversation is named by its first exchange), then the button.
    spacesNewLabel.textContent = "New conversation title (optional)";
    spacesNewName.placeholder = "Conversation title (optional)";
    spacesNewName.maxLength = SPACE_TITLE_MAX;
    placeSpacesNew(true);
    spacesHint.hidden = true;
    spacesNewName.value = "";
    clearSpacesList();
    manageBar(view);
    focusSpacesTitle();
    setSpacesStatus(creationNoticeFor(view) || deletionNoticeFor(view) || "Loading…");
    var asked = createdSeq;
    var read = spacesRequest("GET", spaceUrl(space.id, "/conversations?limit=" + SPACE_PAGE_MAX));
    reconcileDeletionsIn(space.id);       // Each read of this list also reads any unknown deletion's conversation.
    return read.then(function (r) {
      if (spacesView !== view) return;
      if (!readConversations(view, r)) {
        // A Space the server no longer has holds no conversation: nothing is left to reconcile there.
        if (r.status === 404 && r.data && r.data.error === "not_found") reconcileCreation(space.id, asked);
        conversationsFailed(view, true);
        return;
      }
      reconcileCreation(space.id, asked);    // Shown: an uncertain creation here can now be seen in it, or not.
      withCreated(space.id, asked, view.conversations);
      renderConversations(view);
    }, function () {
      if (spacesView === view) conversationsFailed(view, true);
    });
  }

  // The creation notice that applies to this Space's list: the last creation's failure said there, or else this
  // account's uncertain creation there that is not reconciled yet (its guard holds until a list of it is shown).
  function creationWarningFor(view) {
    if (!view || view.kind !== "space") return null;
    if (creationNotice && creationNotice.spaceId === view.space.id) return creationNotice.text;
    var earlier = earlierCreation();
    return earlier && earlier.outcome === "uncertain" && earlier.space.id === view.space.id ? COPY_SPACES_CREATE_UNCERTAIN
      : null;
  }

  /* A list of the open Space's conversations could not be read. A creation's warning for this Space stays said beside
     the failure (an uncertain one is still not reconciled, so no other creation is made), and, on the first page,
     Try again reads the list again (only the list: the creation is never sent again). */
  function conversationsFailed(view, firstPage) {
    var warning = creationWarningFor(view) || deletionNoticeFor(view);
    setSpacesStatus(warning ? warning + " " + COPY_SPACES_FAILED : COPY_SPACES_FAILED);
    if (!warning || !firstPage) return;
    addListRetry(view);
  }

  // Try again for this Space's list: read again, with any unknown deletion's conversation (nothing is sent again).
  function addListRetry(view) {
    var row = document.createElement("li");
    row.className = "spaces-more-row";
    var again = spacesButton("Try again", "spaces-earlier", function () {
      if (spacesView === view) showCreationSpace(view.space);
    });
    again.setAttribute("aria-describedby", "spaces-status");
    row.appendChild(again);
    spacesList.appendChild(row);
  }

  /* A Space can hold more conversations than one page (50). The rest are never silently left out: the list
     ends with Show more conversations while the server has more. */
  function loadMoreConversations(view, button) {
    if (spacesView !== view || !view.nextCursor) return;
    button.disabled = true;
    spacesRequest("GET", spaceUrl(view.space.id, "/conversations?limit=" + SPACE_PAGE_MAX + "&cursor=" + view.nextCursor))
      .then(function (r) {
        if (spacesView !== view) return;
        var before = view.conversations.length;
        if (!readConversations(view, r)) {
          button.disabled = false;
          conversationsFailed(view, false);     // Show more conversations stays: it is the way to try again.
          return;
        }
        renderConversations(view);
        // Focus follows to the first conversation just added (the button it was on is gone).
        var items = spacesList.querySelectorAll(".spaces-item, .spaces-edit-row button");
        var target = spacesList.children[before];
        target = target ? target.querySelector("button") : items[items.length - 1];
        if (target) target.focus();
      }, function () {
        if (spacesView !== view) return;
        button.disabled = false;
        conversationsFailed(view, false);
      });
  }

  /* Managing the open Space (in the dialog's Space view): rename it, set its instructions, delete it.
     Each change carries the version the page last read; a change made elsewhere meanwhile is refused
     by the server (version_conflict) and the page says so instead of overwriting it. */
  var SPACE_INSTRUCTIONS_MAX = 8000;
  var COPY_SPACE_SAVE_FAILED = "Kalillac couldn't save that. Please try again.";
  var COPY_SPACE_CHANGED = "This Space was changed somewhere else. Open it again to see the latest.";
  // A conversation deletion this page cannot confirm either way (an error answer, or none): never sent again; the
  // conversation is read to find out, and its Space's count is not shown meanwhile.
  var COPY_SPACE_DELETE_UNCERTAIN = "Kalillac couldn't confirm that the conversation was deleted.";
  var COPY_CONVERSATION_GONE = "This conversation was deleted. Anything you hadn’t sent is still in the message box.";
  var spacesManage = document.getElementById("spaces-manage");

  function spacesButton(label, className, onClick) {
    var button = document.createElement("button");
    button.type = "button";
    button.className = className;
    button.textContent = label;
    button.addEventListener("click", onClick);
    return button;
  }

  function clearManage() {
    if (!spacesManage) return;
    while (spacesManage.firstChild) spacesManage.removeChild(spacesManage.firstChild);
  }

  function hideManage() {
    clearManage();
    if (spacesManageGroup) spacesManageGroup.hidden = true;
  }

  /* A Space's Conversations tab (Phase 5 navigation): the conversations, each with its own options menu (Rename,
     Delete), above them New conversation; the Space's own menu (Rename, Delete Space) beside its name; its
     instructions in the second tab. Every change is the same request as before, confirmed the same way. */
  function manageBar(view) {
    clearManage();
    if (spacesManageGroup) spacesManageGroup.hidden = true;
    setSpacesMode("space");
    selectSpacesTab("conversations");
  }

  // ---- the small options menus (the Space's, and each conversation's) ----
  function closeSpacesMenus(except) {
    if (!spacesDialog) return;
    Array.prototype.forEach.call(spacesDialog.querySelectorAll(".spaces-menu"), function (menu) {
      if (menu === except || menu.hidden) return;
      menu.hidden = true;
      var opener = menu.parentNode && menu.parentNode.querySelector(".spaces-more-btn");
      if (opener) opener.setAttribute("aria-expanded", "false");
    });
  }

  function menuItems(menu) {
    return Array.prototype.slice.call(menu.querySelectorAll("button")).filter(function (b) { return !b.disabled; });
  }

  // A menu button and its menu: opened by click (focus to its first item), closed by Escape (focus back to the
  // button, the dialog stays), by a click elsewhere or by focus leaving it; Up and Down move through it.
  function wireSpacesMenu(button, menu) {
    button.addEventListener("click", function () {
      var open = menu.hidden;
      closeSpacesMenus();
      menu.hidden = !open;
      button.setAttribute("aria-expanded", open ? "true" : "false");
      if (open && menuItems(menu)[0]) menuItems(menu)[0].focus();
    });
    menu.addEventListener("keydown", function (event) {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        closeSpacesMenus();
        button.focus();
        return;
      }
      var step = event.key === "ArrowDown" ? 1 : event.key === "ArrowUp" ? -1 : 0;
      if (!step) return;
      event.preventDefault();
      var all = menuItems(menu);
      var at = all.indexOf(document.activeElement);
      if (all.length) all[(at + step + all.length) % all.length].focus();
    });
    menu.parentNode.addEventListener("focusout", function (event) {
      var to = event.relatedTarget;
      if (to && !menu.parentNode.contains(to)) closeSpacesMenus();
    });
  }

  if (spacesDialog) {
    spacesDialog.addEventListener("mousedown", function (event) {
      var wrap = event.target && event.target.closest ? event.target.closest(".spaces-menu-wrap") : null;
      closeSpacesMenus(wrap ? wrap.querySelector(".spaces-menu") : null);
    });
  }

  function addConversationMenu(view, c, item) {
    var row = item.parentNode;
    row.classList.add("spaces-conv-row");
    var wrap = document.createElement("div");
    wrap.className = "spaces-menu-wrap";
    var button = document.createElement("button");
    button.type = "button";
    button.className = "spaces-more-btn";
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("data-conversation", c.id);
    button.appendChild(spaceIcon("more"));
    var label = document.createElement("span");
    label.className = "sr-only";
    label.textContent = "Options for " + (c.title || "Untitled conversation");
    button.appendChild(label);
    var menu = document.createElement("div");
    menu.className = "spaces-menu";
    menu.hidden = true;
    menu.id = "spaces-conversation-menu-" + c.id;
    button.setAttribute("aria-controls", menu.id);
    menu.appendChild(spacesButton("Rename", "spaces-menu-item", function () {
      closeSpacesMenus();
      renameConversation(view, c, button);
    }));
    menu.appendChild(spacesButton("Delete", "spaces-menu-item spaces-danger", function () {
      closeSpacesMenus();
      confirmDeleteConversation(view, c, button);
    }));
    wrap.appendChild(button);
    wrap.appendChild(menu);
    row.appendChild(wrap);
    wireSpacesMenu(button, menu);
  }

  /* The open Space's conversations: each opened by a click, renamed or deleted from its menu. A rename reads the
     conversation first and sends the version it read, like a Space rename. */
  function renderConversations(view) {
    if (spacesView !== view || !view.conversations) return;
    clearSpacesList();
    view.conversations.forEach(function (c) {
      var open = SPACE && SPACE.space.id === view.space.id && SPACE.conversation.id === c.id;
      // The conversation already on screen: choosing it goes back to it as it is (an unsent draft stays).
      var item = addSpacesItem(c.title || "Untitled conversation", countLabel(c.message_count, "message", "messages"),
        open ? backToOpenConversation : function () { openSpaceConversation(view.space, { id: c.id, title: c.title }, true); },
        "chat");
      if (open) markOpen(item);
      addConversationMenu(view, c, item);
    });
    if (view.nextCursor) {
      var more = document.createElement("li");
      more.className = "spaces-more-row";
      var moreButton = spacesButton("Show more conversations", "spaces-earlier", function () {
        loadMoreConversations(view, moreButton);
      });
      more.appendChild(moreButton);
      spacesList.appendChild(more);
    }
    if (spacesEditToggle) spacesEditToggle.hidden = true;
    // A creation pending, or the last one's failure in this Space, stays said through the list's refreshes; so does
    // a deletion not known to have been made (with Try again once its conversation could not be read).
    setSpacesStatus(creationNoticeFor(view) || deletionNoticeFor(view) ||
                    (view.conversations.length ? "" : COPY_CONVERSATIONS_EMPTY));
    if (deletionCheckFailedIn(view.space.id)) addListRetry(view);
  }

  function conversationUrl(view, c) {
    return spaceUrl(view.space.id, "/conversations/" + c.id);
  }

  /* ---- the confirmation dialog (#space-ask): renaming or deleting a Space or a conversation ----
     A small native modal dialog over the Spaces dialog. The request and every word are this page's; nothing is sent
     until its button is pressed, and Cancel, the close button and Escape change nothing (a request already sent
     still settles, and the Spaces dialog's status says how). A failure keeps it open and says why. Focus goes back
     to the control that opened it, or, when that control is gone, to what the success named. */
  var spaceAsk = document.getElementById("space-ask");
  var spaceAskForm = document.getElementById("space-ask-form");
  var spaceAskTitle = document.getElementById("space-ask-title-text");
  var spaceAskText = document.getElementById("space-ask-text");
  var spaceAskField = document.getElementById("space-ask-field");
  var spaceAskLabel = document.getElementById("space-ask-label");
  var spaceAskInput = document.getElementById("space-ask-input");
  var spaceAskError = document.getElementById("space-ask-error");
  var spaceAskConfirm = document.getElementById("space-ask-confirm");
  var spaceAskCancel = document.getElementById("space-ask-cancel");
  var spaceAskX = document.getElementById("space-ask-x");
  var asking = null;     // {submit, returnTo, busy} for the question open now

  function shownElement(el) {
    return !!el && el.isConnected !== false && document.documentElement.contains(el) && el.getClientRects().length > 0;
  }

  function openAsk(options) {
    if (!spaceAsk || !spaceAskForm || typeof spaceAsk.showModal !== "function" || !spacesDialog.open) return false;
    if (spaceAsk.open) spaceAsk.close();
    spaceAskTitle.textContent = options.title;
    spaceAsk.setAttribute("data-tone", options.danger ? "danger" : "normal");
    spaceAskText.textContent = options.text || "";
    spaceAskText.hidden = !options.text;
    spaceAskField.hidden = !options.label;
    if (options.label) {
      spaceAskLabel.textContent = options.label;
      spaceAskInput.maxLength = options.max;
      spaceAskInput.value = options.value || "";
    }
    spaceAskError.textContent = "";
    spaceAskConfirm.textContent = options.confirm;
    spaceAskConfirm.disabled = false;
    asking = { submit: options.submit, returnTo: options.returnTo || null, busy: false, label: !!options.label,
               subject: options.subject || null };
    spaceAsk.showModal();
    if (options.label) {
      spaceAskInput.focus();
      spaceAskInput.select();
    } else {
      spaceAskCancel.focus();         // The safe choice has focus first.
    }
    return true;
  }

  function focusAfterAsk(question) {
    if (!question || !spacesDialog.open) return;
    var back = typeof question.returnTo === "function" ? question.returnTo() : question.returnTo;
    if (shownElement(back)) back.focus();
    else focusSpacesTitle();
  }

  // Closes the question; focus goes at once to `then` (a control the success left in place) or back to its opener.
  function closeAsk(then) {
    var question = asking;
    if (question && then) question.returnTo = then;
    asking = null;
    if (spaceAsk && spaceAsk.open) spaceAsk.close();
    focusAfterAsk(question);
  }

  if (spaceAsk && spaceAskForm) {
    spaceAskForm.addEventListener("submit", function (event) {
      event.preventDefault();
      var question = asking;
      if (!question || question.busy || !spaceAsk.open) return;
      var value = question.label ? spaceAskInput.value : null;
      if (question.label && !value.trim()) { spaceAskInput.focus(); return; }
      question.busy = true;
      spaceAskConfirm.disabled = true;
      spaceAskError.textContent = "";
      Promise.resolve(question.submit(value)).then(function (outcome) {
        question.busy = false;
        if (asking !== question || !spaceAsk.open) return;
        if (outcome && outcome.error) {
          spaceAskConfirm.disabled = false;
          spaceAskError.textContent = outcome.error;
          if (question.label) spaceAskInput.focus();
          return;
        }
        closeAsk(outcome && outcome.focus);
      });
    });
    var cancelAsk = function () { closeAsk(null); };
    spaceAskCancel.addEventListener("click", cancelAsk);
    spaceAskX.addEventListener("click", cancelAsk);
    // Escape (or any other way it closes by itself): Cancel, focus back to its opener.
    spaceAsk.addEventListener("close", function () {
      if (spaceAsk.open) return;        // Opened again meanwhile: this late event belongs to the earlier question.
      var question = asking;
      asking = null;
      focusAfterAsk(question);
    });
  }

  // The conversation's options button once the list is drawn again (the earlier one is gone).
  function conversationMenuButton(id) {
    return function () {
      return spacesList.querySelector('.spaces-more-btn[data-conversation="' + id + '"]') || spacesTitle;
    };
  }

  function renameConversation(view, c, opener) {
    openAsk({
      title: "Rename conversation", label: "Conversation title", value: c.title || "", max: SPACE_TITLE_MAX,
      confirm: "Rename", returnTo: opener,
      submit: function (value) {
        var title = value.trim();
        setSpacesStatus("Saving…");
        return spacesRequest("GET", conversationUrl(view, c) + "?limit=1").then(function (r) {
          var current = r.data && r.data.conversation;
          if (spacesView !== view) return null;
          if (r.status !== 200 || !current || current.id !== c.id || typeof current.version !== "number") {
            throw new Error("read");
          }
          return spacesRequest("PATCH", conversationUrl(view, c), { title: title, expected_version: current.version });
        }).then(function (r) {
          if (!r || spacesView !== view) return {};
          var saved = r.data && r.data.conversation;
          if (r.status === 200 && saved && saved.id === c.id && validName(saved.title, SPACE_TITLE_MAX)) {
            c.title = saved.title;
            if (SPACE && SPACE.conversation.id === c.id) {
              SPACE.conversation.title = saved.title;
              showSpaceBarNames();
            }
            navRenameConversation(view.space.id, c.id, saved.title);
            renderConversations(view);
            setSpacesStatus("Renamed.");
            return { focus: conversationMenuButton(c.id) };
          }
          var problem = r.data && r.data.error === "version_conflict" ? COPY_SPACE_CHANGED : COPY_SPACE_SAVE_FAILED;
          setSpacesStatus(problem);
          return { error: problem };
        }).then(null, function () {
          if (spacesView !== view) return {};
          setSpacesStatus(COPY_SPACE_SAVE_FAILED);
          return { error: COPY_SPACE_SAVE_FAILED };
        });
      }
    });
  }

  function confirmDeleteConversation(view, c, opener) {
    openAsk({
      title: "Delete conversation", danger: true, confirm: "Delete conversation", returnTo: opener, subject: c.id,
      text: "Delete “" + (c.title || "Untitled conversation") + "”? This can’t be undone.",
      submit: function () {
        if (inFlight) return {};
        setSpacesStatus("Deleting…");
        var gone = noteDeleting(view.space.id, c.id);
        // Its outcome is recorded whatever the dialog shows now (conversationGone: the lists, the screen, the count),
        // and its 204 bars the conversation as a destination even when that answer reaches nothing else (settled: also
        // while the account's content is withheld).
        var confirmed = function (status) {
          if (status !== 204) return;
          noteGone(gone.owner, gone.spaceId, gone.id);
          leaveGoneConversation();
        };
        return spacesRequest("DELETE", conversationUrl(view, c), undefined, undefined, undefined, confirmed).then(function (r) {
          deletionEnded(gone, r.status === 204);
          if (spacesView !== view) return {};
          if (r.status !== 204) {
            setSpacesStatus(COPY_SPACE_DELETE_UNCERTAIN);
            return { error: COPY_SPACE_DELETE_UNCERTAIN };
          }
          setSpacesStatus("Conversation deleted.");
          return { focus: function () { return spacesList.querySelector(".spaces-item") || spacesNewSubmit; } };
        }, function () {
          deletionEnded(gone, false);
          if (spacesView !== view) return {};
          setSpacesStatus(COPY_SPACE_DELETE_UNCERTAIN);
          return { error: COPY_SPACE_DELETE_UNCERTAIN };
        });
      }
    });
  }

  // The Space as the server has it now (name, instructions, version), or null.
  function readSpace(view) {
    return spacesRequest("GET", spaceUrl(view.space.id)).then(function (r) {
      var s = r.data && r.data.space;
      if (spacesView !== view || r.status !== 200 || !s || s.id !== view.space.id || !validName(s.name, SPACE_NAME_MAX)
          || typeof s.instructions !== "string" || typeof s.version !== "number") return null;
      return s;
    }, function () { return null; });
  }

  // A Space's name as the server saved it: the dialog's title, the Space bar and My Spaces follow.
  function applySpaceName(view, saved) {
    view.space.name = saved.name;
    spacesTitle.textContent = saved.name;
    if (SPACE && SPACE.space.id === saved.id) {
      SPACE.space.name = saved.name;
      showSpaceBarNames();
    }
    navRenameSpace(saved.id, saved.name);
  }

  // Rename: the Space is read first (its current name and version), then renamed with that version.
  function renameSpace(view) {
    setSpacesStatus("Loading…");
    readSpace(view).then(function (s) {
      if (spacesView !== view) return;
      if (!s) { setSpacesStatus(COPY_SPACES_FAILED); return; }
      setSpacesStatus("");
      openAsk({
        title: "Rename Space", label: "Space name", value: s.name, max: SPACE_NAME_MAX, confirm: "Rename",
        returnTo: spaceMenuBtn,
        submit: function (value) {
          setSpacesStatus("Saving…");
          return spacesRequest("PATCH", spaceUrl(view.space.id), { name: value.trim(), expected_version: s.version })
            .then(function (r) {
              if (spacesView !== view) return {};
              var saved = r.data && r.data.space;
              if (r.status === 200 && saved && saved.id === view.space.id && validName(saved.name, SPACE_NAME_MAX)) {
                applySpaceName(view, saved);
                setSpacesStatus("Renamed.");
                return {};
              }
              var problem = r.data && r.data.error === "version_conflict" ? COPY_SPACE_CHANGED : COPY_SPACE_SAVE_FAILED;
              setSpacesStatus(problem);
              return { error: problem };
            }, function () {
              if (spacesView !== view) return {};
              setSpacesStatus(COPY_SPACE_SAVE_FAILED);
              return { error: COPY_SPACE_SAVE_FAILED };
            });
        }
      });
    });
  }

  /* The Instructions tab: the instructions as the server holds them now (read when the tab is chosen), saved with the
     version read; a change made elsewhere meanwhile is refused (version_conflict) and reported, never overwritten.
     Cancel, or the Conversations tab, leaves them as they were. */
  function editSpace(view, field) {
    if (field === "name") { renameSpace(view); return; }
    selectSpacesTab("instructions");
    clearManage();
    setSpacesMode("space-edit");          // The conversation list steps aside while the tab is open.
    setSpacesStatus("Loading…");
    readSpace(view).then(function (s) {
      if (spacesView !== view || !spacesTabInstructions ||
          spacesTabInstructions.getAttribute("aria-selected") !== "true") return;
      if (!s) { setSpacesStatus(COPY_SPACES_FAILED); return; }
      setSpacesStatus("");
      clearManage();
      if (spacesManageGroup) spacesManageGroup.hidden = false;
      var form = document.createElement("form");
      form.className = "spaces-edit";
      var label = document.createElement("label");
      label.className = "spaces-edit-label";
      label.htmlFor = "spaces-edit-field";
      label.textContent = "Space instructions";
      var box = document.createElement("textarea");
      box.id = "spaces-edit-field";
      // What instructions do, plainly: they travel with every message in this Space and nowhere else.
      var help = document.createElement("p");
      help.className = "spaces-edit-help";
      help.id = "spaces-edit-help";
      help.textContent = "Sent with every message in this Space, and only this Space: for example your role, " +
        "the tone you prefer, or background to keep in mind. Leave empty for none.";
      box.setAttribute("aria-describedby", "spaces-edit-help");
      box.placeholder = "For example: I’m preparing a product launch. Keep answers short and practical.";
      box.className = "spaces-edit-field";
      box.maxLength = SPACE_INSTRUCTIONS_MAX;
      box.value = s.instructions;
      box.rows = 6;
      var actions = document.createElement("div");
      actions.className = "spaces-edit-actions";
      var save = document.createElement("button");
      save.type = "submit";
      save.className = "spaces-manage-btn spaces-primary";
      save.setAttribute("data-kind", "primary");
      save.textContent = "Save";
      actions.appendChild(spacesButton("Cancel", "spaces-manage-btn", function () {
        manageBar(view);
        renderConversations(view);
        if (spacesTabConversations) spacesTabConversations.focus();
      }));
      actions.appendChild(save);
      form.appendChild(label);
      form.appendChild(help);
      form.appendChild(box);
      form.appendChild(actions);
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        save.disabled = true;
        setSpacesStatus("Saving…");
        spacesRequest("PUT", spaceUrl(view.space.id, "/instructions"), { instructions: box.value, expected_version: s.version })
          .then(function (r) {
            if (spacesView !== view) return;
            var saved = r.data && r.data.space;
            if (r.status === 200 && saved && saved.id === view.space.id && validName(saved.name, SPACE_NAME_MAX)) {
              applySpaceName(view, saved);
              manageBar(view);
              renderConversations(view);
              setSpacesStatus("Instructions saved.");
              if (spacesTabInstructions) spacesTabInstructions.focus();
              return;
            }
            save.disabled = false;
            setSpacesStatus(r.data && r.data.error === "version_conflict" ? COPY_SPACE_CHANGED : COPY_SPACE_SAVE_FAILED);
          }, function () {
            if (spacesView !== view) return;
            save.disabled = false;
            setSpacesStatus(COPY_SPACE_SAVE_FAILED);
          });
      });
      spacesManage.appendChild(form);
      box.focus();
    });
  }

  function confirmDeleteSpace(view) {
    openAsk({
      title: "Delete Space", danger: true, confirm: "Delete Space", returnTo: spaceMenuBtn,
      text: "Delete “" + view.space.name + "”? This will remove the Space and all of its conversations. " +
            "This action cannot be undone.",
      submit: function () {
        if (inFlight) return {};
        setSpacesStatus("Deleting…");
        var owner = accountOwner;
        // Every conversation in it is gone: never a destination again, whatever the dialog shows when this answers.
        var confirmed = function (status) {
          if (status !== 204) return;
          noteGone(owner, view.space.id, null);
          leaveGoneConversation();
        };
        return spacesRequest("DELETE", spaceUrl(view.space.id), undefined, undefined, undefined, confirmed).then(function (r) {
          if (spacesView !== view) return {};
          if (r.status !== 204) {
            setSpacesStatus(COPY_SPACE_SAVE_FAILED);
            return { error: COPY_SPACE_SAVE_FAILED };
          }
          if (SPACE && SPACE.space.id === view.space.id) leaveSpace();
          navRemoveSpace(view.space.id);
          showSpacesList().then(function () { setSpacesStatus("Space deleted."); });
          return { focus: spacesTitle };
        }, function () {
          if (spacesView !== view) return {};
          setSpacesStatus(COPY_SPACE_SAVE_FAILED);
          return { error: COPY_SPACE_SAVE_FAILED };
        });
      }
    });
  }

  function createInSpaces(event) {
    event.preventDefault();
    var view = spacesView;
    if (!view) return;
    var value = spacesNewName.value.trim();
    if (view.kind === "spaces") {
      if (!value) { spacesNewName.focus(); return; }
      setSpacesStatus("Creating…");
      spacesRequest("POST", "/api/spaces", { name: value, instructions: "" }).then(function (r) {
        if (spacesView !== view) return;
        var space = r.data && r.data.space;
        if (r.status !== 201 || !space || !SPACE_ID_RE.test(space.id) || !validName(space.name, SPACE_NAME_MAX)) {
          setSpacesStatus(COPY_SPACES_CREATE_FAILED);
          return;
        }
        spacesNewName.value = "";
        navAddSpace({ id: space.id, name: space.name });
        showSpace({ id: space.id, name: space.name });
      }, function () {
        if (spacesView === view) setSpacesStatus(COPY_SPACES_CREATE_FAILED);
      });
      return;
    }
    // Replacing a temporary conversation on screen is confirmed first (confirmLeavingTemporary), before the
    // server creates anything: Cancel leaves the screen, the draft and the Space exactly as they were.
    // While a transition or a creation is pending, New conversation is refused (no second request, no second
    // confirmation); the title typed here stays in the field.
    if (transition) return;
    if (creating) { setSpacesStatus(COPY_CREATING_CONVERSATION); return; }
    var earlier = earlierCreation();
    if (earlier) { creationRefusedFor(earlier); return; }
    confirmLeavingTemporary(function () {
      if (spacesView !== view || transition || creating) return;
      // Always a new conversation: an empty one already in the Space is never reused, emptied or replaced.
      createConversation(view.space, value, "dialog");
    });
  }

  /* Entering a Space conversation (Phase 4B final corrections) is one operation at a time: transitions are serialized.
     An operation is begun once the customer has confirmed (or nothing needed confirming), before its request, and has
     its own identity. While it is pending, no other conversation can be chosen, Start is refused, and the
     confirmation is not offered again; the Spaces dialog says it is busy. Only the pending operation's own answer
     may enter a Space, and only while it is still the pending one: closing the Spaces dialog (Close or Escape)
     abandons it, so its answer, whenever it comes, changes nothing. A conversation the server has already created
     stays in that Space's list (a request cannot be taken back). A failed answer ends the operation with the failure
     message and leaves the temporary conversation, the draft and the composer's selections as they were. This guards
     this page only; it is not a promise that the server creates each conversation exactly once.

     Phase 5 navigation: a conversation can also be chosen in My Spaces (the wide screen's side panel, or the phone's
     drawer). The operation remembers where it was chosen (its origin: "dialog", "side" or "drawer") and is abandoned
     when that place is dismissed (the dialog or the drawer closed, the side panel hidden), when a message is sent or
     retried, when the Space is exited, when the Spaces dialog is opened, and whenever the account is being confirmed
     or its content is withheld. So a late answer never reopens what was dismissed, and never replaces the
     conversation once a message has been sent. */
  var transition = null;
  var transitionSeq = 0;

  /* Creating a conversation (Spaces conversation integrity, 2026-12-05; lifecycle completion). The Space bar's New
     conversation and the Conversations dialog's New conversation are one creation, `createConversation`. Two things
     are kept apart:
       * the request, owned by the account it was made for (CREATIONS[account]), from the moment it is made until its
         outcome is known: a confirmed creation, a confirmed refusal, or, when the outcome cannot be known, until a list
         of that Space's conversations read after it has been shown (reconciled). Nothing on the screen owns it: an
         account check, the account switched away from and back to, Exit Space or a closed dialog leave it in place,
         and while it is there no other creation request is made for that account on this page;
       * the wait on screen (`creating`), from the request until its outcome, unless the customer moves on first
         (Exit Space, dismissing the dialog it was asked in, or the account's content withheld). While it lasts nothing
         is sent (Enter, Send, the form, both retries; the draft stays in the box), no other conversation can be opened,
         and the Space bar's status and the dialog's status read "Creating conversation…".
     The wait is bounded (CREATE_TIMEOUT_MS): then the request is aborted and the outcome is uncertain, because the
     server may have created the conversation all the same. Every New conversation creates a distinct conversation;
     an empty one already in the Space is never reused, emptied or replaced.
     Outcomes. A 201 naming a conversation is a confirmed creation: entered when the customer is still waiting where
     it was asked (the same open conversation, or the same temporary one, for the same account, nothing being answered);
     otherwise only listed. During an account check it waits for the same account to be confirmed, and is then entered
     (or listed). Only the refusals POST /api/spaces/{id}/conversations makes before it writes anything (CREATE_REFUSALS:
     the request guard, authentication, the body, a missing Space, the conversation limit) are confirmed refusals.
     Anything else (another 4xx, a 5xx, no answer, the wait ended, an unreadable or unexpected answer, an exception) is
     uncertain: said as such, never retried, and the Space's list is read again and shown before another creation is
     made. A late confirmation, after the wait ended, lists the conversation and never opens it.
     A conversation the server confirms is remembered (CREATED), so a list read before it was confirmed and answered
     after it can never hide it, and My Spaces counts it exactly once (navCount: a count read before its request
     was sent is one short of it; one read after its confirmation includes it; one that overlapped it is read again).
     A failure stays said in the Space's list (creationNotice) through its refreshes until the dialog is dismissed,
     also when that list itself cannot be read (said beside the failure, with Try again for the list only); the
     conversation on screen, its save status, the draft and the typed title are kept.
     Every step runs through creationStep: whatever it throws, its creation ends and releases only its own guards (each
     is checked against the creation that holds it), never a newer one's. The server has no idempotency key for this
     request: the guard is this page's alone, and an aborted request may still be completed by the server. */
  var CREATE_TIMEOUT_MS = 25000;
  // The refusals POST /api/spaces/{id}/conversations answers before any write (kalillac_spaces/router.py,
  // kalillac_accounts/request_guard.py, expected_account.py): status and the server's own error code, both exact.
  var CREATE_REFUSALS = {
    401: ["not_authenticated"],
    403: ["origin_rejected", "email_verification_required", "account_unavailable"],
    404: ["not_found"],
    409: ["conversation_limit_reached", "account_changed"],
    413: ["body_too_large"],
    415: ["json_required"],
    422: ["invalid_request"]
  };
  var creating = null;         // The creation the customer is waiting for on screen (holds sends and transitions).
  var CREATIONS = {};          // Per account: its creation request not yet known to have ended (or to be reconciled).
  var creationSeq = 0;
  var creationNotice = null;   // {spaceId, text}: the last creation's failure, said in that Space's list
  var CREATED = [];            // [{spaceId, id, title, seq, sent, confirmed}]: conversations this page created, as the
                               // server confirmed them (sent, confirmed: their places on countClock)
  var createdSeq = 0;          // Counts confirmations and uncertain outcomes: a list asked later is newer than them.
  var DELETED = [];            // [{spaceId, id, sent, ended, deleted}]: conversation deletions this page asked for
                               // (sent, ended: their places on countClock; deleted: the server confirmed it, 204)
  // Orders, for My Spaces' conversation counts, each Spaces read (asked, answered) against each creation and deletion
  // request (sent, then confirmed or ended): a count read before a request was sent cannot include it; one read after
  // it ended does; one whose read overlapped the request may or may not, and is not shown until the Spaces are read
  // again (navCount). A deletion that ended without confirmation (an error or no answer) may or may not have been made:
  // the counts are read again before one is shown.
  var countClock = 0;

  function creationAccount() {
    var expected = expectedAccount();
    return expected === null ? "" : expected;
  }

  // A creation the customer is still waiting for: it holds sends and other transitions.
  function creationHolds() {
    return !!creating;
  }

  // This account's creation request that has not ended, or whose uncertain outcome is not yet reconciled.
  function earlierCreation() {
    var account = creationAccount();
    return Object.prototype.hasOwnProperty.call(CREATIONS, account) ? CREATIONS[account] : null;
  }

  function creationNoticeFor(view) {
    if (creating) return COPY_CREATING_CONVERSATION;
    var earlier = earlierCreation();
    var inSpace = !!view && view.kind === "space";
    if (earlier && earlier.outcome === null && inSpace && view.space.id === earlier.space.id) {
      return COPY_CREATING_CONVERSATION;
    }
    if (creationNotice && inSpace && view.space.id === creationNotice.spaceId) return creationNotice.text;
    return null;
  }

  function dialogShowsSpace(spaceId) {
    return spacesDialog.open && !!spacesView && spacesView.kind === "space" && spacesView.space.id === spaceId;
  }

  function noteCreated(op, conversation) {
    var made = { spaceId: op.space.id, id: conversation.id, title: conversation.title, seq: ++createdSeq,
                 sent: op.sent, confirmed: ++countClock };
    CREATED.push(made);
    navCountChanged(made.spaceId, made.sent, true);
    renderNav();
  }

  /* A conversation deletion about to be sent: its place on countClock. Its state (deleted): null while it is not known
     whether it was made (pending: ended 0; unknown: ended, by an error answer or none); true once confirmed (its 204,
     or the conversation read as not found since); false if it was not made (the conversation read as existing, or
     another deletion of it confirmed: the server confirms one deletion of a conversation at most). */
  function noteDeleting(spaceId, id) {
    var gone = { spaceId: spaceId, id: id, sent: ++countClock, ended: 0, deleted: null, checking: null,
                 checkFailed: false, owner: accountOwner };
    DELETED.push(gone);
    return gone;
  }

  // A deletion's request ended: confirmed (204), or not known to have been made. Only a confirmed deletion leaves the
  // lists; its count is derived (navCount), never lowered here. One not known to have been made is never sent again:
  // until the conversation itself is read (reconcileDeletion), its Space's count is not shown, even from a whole list,
  // and its lists are read again.
  function deletionEnded(gone, deleted) {
    if (gone.ended || DELETED.indexOf(gone) < 0) return;    // Forgotten since (the account or its Space is gone).
    gone.ended = ++countClock;
    if (deleted) { deletionSettled(gone, true); return; }
    if (wasDeleted(gone.id)) { gone.deleted = false; return; }   // Another deletion of it was confirmed: not this one.
    navRefreshSpace(gone.spaceId);
    renderNav();
    reconcileDeletion(gone);
    deletionShown(gone.spaceId);
  }

  // The deletion's outcome, now known (ended: when it became known). A confirmed one is counted once: any other
  // deletion of the same conversation then changed nothing. The conversation leaves the lists and the screen.
  function deletionSettled(gone, deleted) {
    gone.checking = null;
    gone.checkFailed = false;
    if (deleted) noteGone(gone.owner, gone.spaceId, gone.id);
    if (deleted && wasDeleted(gone.id)) deleted = false;
    gone.deleted = deleted;
    if (deleted) {
      DELETED.forEach(function (other) {
        if (other !== gone && other.id === gone.id && deletionUnknown(other)) {
          other.deleted = false;
          other.checking = null;
        }
      });
      conversationGone(gone.spaceId, gone.id);       // Shown there (with "Conversation deleted.").
      navCountChanged(gone.spaceId, gone.sent, true);
    } else {
      deletionShown(gone.spaceId);
      if (dialogShowsSpace(gone.spaceId) && !creationNoticeFor(spacesView)) setSpacesStatus(COPY_SPACE_SAVE_FAILED);
    }
    renderNav();
  }

  function deletionUnknown(gone) {
    return gone.ended > 0 && gone.deleted === null;
  }

  function deletionUnknownIn(spaceId) {
    return DELETED.some(function (gone) { return gone.spaceId === spaceId && deletionUnknown(gone); });
  }

  // A deletion not known to have been made whose conversation could not be read: Try again reads it again.
  function deletionCheckFailedIn(spaceId) {
    return DELETED.some(function (gone) {
      return gone.spaceId === spaceId && deletionUnknown(gone) && !gone.checking && gone.checkFailed;
    });
  }

  function wasDeleted(id) {
    return DELETED.some(function (gone) { return gone.deleted === true && gone.id === id; });
  }

  // Deleted here, or being deleted, or not known whether it was: an older answer never opens, lists or chooses it.
  function deletionAsked(id) {
    return DELETED.some(function (gone) { return gone.id === id && gone.deleted !== false; });
  }

  /* Conversations confirmed deleted for an account (their 204, or read as not found since), and Spaces (id null: every
     conversation in them). Kept apart from DELETED, which is forgotten when the account's content is withheld, and
     recorded whether or not the conversation on screen can be left at that moment: a deleted conversation is never a
     destination again (requestReply and every way into it), only for the account it was deleted for. */
  var GONE = [];               // [{owner, spaceId, id}]

  function noteGone(owner, spaceId, id) {
    var known = GONE.some(function (g) { return g.owner === owner && g.spaceId === spaceId && g.id === id; });
    if (!known) GONE.push({ owner: owner, spaceId: spaceId, id: id });
  }

  function destinationGone(spaceId, id) {
    return GONE.some(function (g) {
      return g.owner === accountOwner && g.spaceId === spaceId && (g.id === null || g.id === id);
    });
  }

  function spaceDestinationGone() {
    return !!SPACE && destinationGone(SPACE.space.id, SPACE.conversation.id);
  }

  /* The conversation on screen, deleted: left (leaveSpace: its draft stays in the box, unsent) as soon as nothing holds
     it there: at once, when the message being answered there ends, or when the same account is confirmed again.
     Decided from what is on screen then, so it never leaves a conversation entered since. */
  function leaveGoneConversation() {
    if (!spaceDestinationGone()) return;
    leaveSpace();
    // Said beside the message box (never a silent change of destination); gone with the next message, or once another
    // conversation is entered.
    if (!SPACE) showHandoffNotice(COPY_CONVERSATION_GONE);
  }

  /* An unknown deletion's reconciliation: the conversation itself is read (a read only, never the deletion again).
     Not found: it was deleted (before now); found: it was not. Any other answer, or none, leaves it unknown, said with
     Try again. One read at a time; an answer for a deletion settled or forgotten since changes nothing. */
  function reconcileDeletion(gone) {
    if (!deletionUnknown(gone) || gone.checking || DELETED.indexOf(gone) < 0) return;
    var check = gone.checking = {};
    gone.checkFailed = false;
    var done = function (deleted) {
      if (gone.checking !== check || DELETED.indexOf(gone) < 0 || !deletionUnknown(gone)) return;
      if (deleted === null) {
        gone.checking = null;
        gone.checkFailed = true;
        renderNav();
        deletionShown(gone.spaceId);
        return;
      }
      gone.ended = ++countClock;
      deletionSettled(gone, deleted);
    };
    spacesRequest("GET", spaceUrl(gone.spaceId, "/conversations/" + gone.id + "?limit=1"), undefined, "low")
      .then(function (r) {
        var c = r.data && typeof r.data === "object" ? r.data.conversation : null;
        if (r.status === 404 && r.data && r.data.error === "not_found") done(true);
        else if (r.status === 200 && c && typeof c === "object" && c.id === gone.id) done(false);
        else done(null);
      }, function () { done(null); });
  }

  function reconcileDeletionsIn(spaceId) {
    DELETED.forEach(function (gone) { if (gone.spaceId === spaceId) reconcileDeletion(gone); });
    renderNav();
  }

  // A conversation the server confirms deleted: out of My Spaces and the dialog's list, and left if it is on screen
  // (nothing is sent to it again); a question about deleting it is closed.
  function conversationGone(spaceId, id) {
    navRemoveConversation(spaceId, id);
    // Never mid-send, nor while the account is being confirmed: left when that ends (leaveGoneConversation).
    leaveGoneConversation();
    if (asking && asking.subject === id && !asking.busy) closeAsk();     // Not the deletion being answered now.
    var view = spacesView;
    if (view && view.kind === "space" && view.space.id === spaceId && view.conversations) {
      view.conversations = view.conversations.filter(function (c) { return c.id !== id; });
      renderConversations(view);
      if (spacesDialog.open) setSpacesStatus("Conversation deleted.");
    }
  }

  // The dialog's list of this Space, when shown, says the deletions' state again.
  function deletionShown(spaceId) {
    if (dialogShowsSpace(spaceId) && spacesView.conversations) renderConversations(spacesView);
  }

  function deletionNoticeFor(view) {
    return view && view.kind === "space" && deletionUnknownIn(view.space.id) ? COPY_SPACE_DELETE_UNCERTAIN : null;
  }

  // A list of a Space's conversations asked for when createdSeq was `asked`: every conversation created since then and
  // missing from it is added at the top (the list was read before the server confirmed it).
  function withCreated(spaceId, asked, list) {
    CREATED.forEach(function (made) {
      if (made.spaceId !== spaceId || made.seq <= asked || deletionAsked(made.id)) return;
      if (list.some(function (c) { return c.id === made.id; })) return;
      list.unshift({ id: made.id, title: made.title, message_count: null });
    });
    return list;
  }

  // The Conversations dialog's list of a Space, read now (opening the dialog when it is closed); the title typed for it
  // is kept.
  function showCreationSpace(space, title) {
    var typed = dialogShowsSpace(space.id) ? spacesNewName.value : "";
    if (spacesDialog.open) showSpace(space);
    else if (!openSpacesDialog(space)) return;
    if (title || typed) spacesNewName.value = title || typed;
  }

  // A list of this Space's conversations, asked when createdSeq was `asked`, was shown: an uncertain creation there
  // that ended before it was asked is reconciled (the customer can see whether it exists).
  function reconcileCreation(spaceId, asked) {
    var op = earlierCreation();
    if (op && op.outcome === "uncertain" && op.space.id === spaceId && asked >= op.reconcileAfter) {
      delete CREATIONS[op.account];
    }
  }

  // origin: "bar" (the Space bar) or "dialog" (the Conversations dialog). title: the optional title typed there.
  function createConversation(space, title, origin) {
    if (creating || transition || inFlight || accountWithheld()) return false;
    var earlier = earlierCreation();
    if (earlier) {
      creationRefusedFor(earlier);
      return false;
    }
    var op = creating = CREATIONS[creationAccount()] = {
      token: ++creationSeq, account: creationAccount(), space: space, title: title || "", origin: origin, from: SPACE,
      generation: authGeneration, outcome: null, responded: false, parked: null, reconcileAfter: 0, timer: null, sent: 0,
      controller: typeof AbortController === "function" ? new AbortController() : null,
      saveState: SPACE && spaceSave ? spaceSave.getAttribute("data-state") : null
    };
    creationNotice = null;
    setTransitionBusy(true);            // The lists are marked busy, as for any pending operation.
    if (spaceNew) spaceNew.disabled = true;
    if (SPACE) setSaveState("creating");
    if (spacesDialog.open) setSpacesStatus(COPY_CREATING_CONVERSATION);
    syncSendEnabled();
    creationStep(op, function () {
      op.timer = setTimeout(function () { creationStep(op, function () { creationTimedOut(op); }); }, CREATE_TIMEOUT_MS);
      var request;
      op.sent = ++countClock;
      try {
        request = spacesRequest("POST", spaceUrl(space.id, "/conversations"), title ? { title: title } : {}, undefined,
                                op.controller ? op.controller.signal : undefined,
                                function (status) { creationStep(op, function () { creationResponded(op, status); }); });
      } catch (e) {
        request = Promise.reject(e);
      }
      request.then(function (r) { creationStep(op, function () { creationAnswered(op, r); }); },
                   function () { creationStep(op, function () { creationAnswered(op, null); }); });
    });
    return true;
  }

  /* One step of the creation `op`. Whatever it throws, `op` ends (uncertain, if nothing decided it) and its own
     guards are released: the wait on screen only if `op` still holds it, the request's only if `op` still owns it. */
  function creationStep(op, work) {
    var failed = false;
    try {
      work();
    } catch (e) {
      failed = true;
    } finally {
      if (failed) settleCreation(op, "uncertain");
      if (op.outcome !== null && !op.parked) releaseCreation(op);
    }
  }

  // Decides the outcome of `op` once (it cannot be changed afterwards): its timer stops; a confirmed outcome ends the
  // request's ownership, an uncertain one keeps it until a list read after now is shown (reconcileCreation).
  function settleCreation(op, outcome) {
    if (op.outcome !== null) return false;
    op.outcome = outcome;
    if (op.timer !== null) clearTimeout(op.timer);
    op.timer = null;
    if (outcome === "uncertain") op.reconcileAfter = ++createdSeq;
    else if (CREATIONS[op.account] === op) delete CREATIONS[op.account];
    renderNav();                      // A count that waited for this outcome (navCount) is derived again.
    return true;
  }

  // The server answered (any status), or the request failed: known whether or not the answer still reaches this page.
  function creationResponded(op, status) {
    op.responded = true;
    if (op.outcome !== null || op.generation === authGeneration) return;   // Its answer is read next (creationAnswered).
    // Answered after the account's content was withheld: never read here, so uncertain. Said if this same account is
    // back on the page (another account would have replaced it).
    if (settleCreation(op, "uncertain")) presentCreation(op, "uncertain", null);
  }

  // The wait ended: the request is aborted, and the outcome is uncertain (the server may have created it all the same).
  function creationTimedOut(op) {
    op.timer = null;
    if (!settleCreation(op, "uncertain")) return;
    if (op.controller) {
      try { op.controller.abort(); } catch (e) { /* already settled */ }
    }
    presentCreation(op, "uncertain", null);
  }

  // The conversation a 201 names, or null.
  function createdIn(r) {
    var c = r && r.status === 201 && r.data && typeof r.data === "object" ? r.data.conversation : null;
    if (!c || typeof c !== "object" || !SPACE_ID_RE.test(c.id)) return null;
    return { id: c.id, title: validName(c.title, SPACE_TITLE_MAX) ? c.title : null };
  }

  function confirmedRefusal(r) {
    var codes = r && Object.prototype.hasOwnProperty.call(CREATE_REFUSALS, r.status) ? CREATE_REFUSALS[r.status] : null;
    var code = codes && r.data && typeof r.data === "object" ? r.data.error : null;
    return typeof code === "string" && codes.indexOf(code) !== -1;
  }

  // r: the answer ({status, data}), or null when there was none (a lost or aborted request, an unreadable answer).
  function creationAnswered(op, r) {
    var conversation = createdIn(r);
    if (op.outcome !== null) {
      if (conversation) createdLate(op, conversation);
      return;
    }
    var outcome = conversation ? "created" : confirmedRefusal(r) ? "refused" : "uncertain";
    settleCreation(op, outcome);
    if (conversation) noteCreated(op, conversation);
    presentCreation(op, outcome, conversation);
  }

  // The server confirms, after the wait ended, a conversation this page created: listed (never opened), and no longer
  // uncertain. Only for the same account's content: an answer from before it was withheld is never shown.
  function createdLate(op, conversation) {
    if (op.generation !== authGeneration) return;
    noteCreated(op, conversation);
    if (CREATIONS[op.account] === op) delete CREATIONS[op.account];
    if (creationNotice && creationNotice.op === op) creationNotice = null;
    if (deletionAsked(conversation.id)) return;    // Deleted here since: counted (navCount), never listed.
    navCreated(op.space, conversation);
    if (dialogShowsSpace(op.space.id) && spacesView.conversations) {
      withCreated(op.space.id, createdSeq - 1, spacesView.conversations);
      renderConversations(spacesView);
    }
  }

  // What the outcome changes on screen. During an account check, the customer's own wait is decided once the same
  // account is confirmed (uncoverAccountContent); after the account's content was withheld, nothing.
  function presentCreation(op, outcome, conversation) {
    if (creating === op && accountCovered && !accountHeld) {
      op.parked = { outcome: outcome, conversation: conversation };
      return;
    }
    var here = creating === op && SPACE === op.from && op.generation === authGeneration && !inFlight &&
      !accountWithheld();
    releaseCreation(op);
    if (accountHeld || accountReplacing) return;     // Nothing of the account is on the page now.
    // Created, then deleted here (or being deleted) before this answer arrived: counted once each way (navCount), but
    // never opened, listed or chosen; the conversation on screen, its draft and its sends stay where they were.
    if (outcome === "created" && deletionAsked(conversation.id)) return;
    if (outcome === "created") {
      if (here) {
        if (op.origin === "dialog") spacesNewName.value = "";
        // A new conversation has no messages: it opens without another request.
        enterSpace(op.space, conversation, [], null, true);
        return;
      }
      navCreated(op.space, conversation);   // Not entered (the customer moved on), but it exists: listed.
      if (dialogShowsSpace(op.space.id) && spacesView.conversations) {
        withCreated(op.space.id, createdSeq - 1, spacesView.conversations);
        renderConversations(spacesView);
      }
      return;
    }
    if (outcome === "uncertain") navRefreshSpace(op.space.id);
    creationNotice = { spaceId: op.space.id, op: op,
                       text: outcome === "refused" ? COPY_SPACES_CREATE_FAILED : COPY_SPACES_CREATE_UNCERTAIN };
    if (!here) {
      if (dialogShowsSpace(op.space.id)) setSpacesStatus(creationNotice.text);
      return;
    }
    // Said in the Space's list. An uncertain outcome reads that list again now (never the creation itself), so the
    // customer sees what it holds before creating another; the title typed for it is kept.
    if (!spacesDialog.open || outcome === "uncertain") showCreationSpace(op.space, op.title);
    else if (dialogShowsSpace(op.space.id)) setSpacesStatus(creationNotice.text);
  }

  // A New conversation while this account's earlier creation has not ended, or ended uncertain and is not reconciled:
  // nothing is created; that Space's list says so (and, for an uncertain one, is read again: the reconciliation).
  function creationRefusedFor(earlier) {
    if (earlier.outcome === null) {
      if (spacesDialog.open && !dialogShowsSpace(earlier.space.id)) showCreationSpace(earlier.space);
      else if (spacesDialog.open) setSpacesStatus(COPY_CREATING_CONVERSATION);
      else showCreationSpace(earlier.space);
      return;
    }
    creationNotice = { spaceId: earlier.space.id, op: earlier, text: COPY_SPACES_CREATE_UNCERTAIN };
    showCreationSpace(earlier.space);
  }

  // Ends the wait on screen for `op` (only if `op` holds it): both controls are available again, and the open
  // conversation's save status is what it was before (when nothing else changed it meanwhile).
  function releaseCreation(op) {
    if (!op || creating !== op) return false;
    creating = null;
    op.parked = null;
    if (!transition) setTransitionBusy(false);
    if (spaceNew) spaceNew.disabled = false;
    if (SPACE && SPACE === op.from && spaceSave && spaceSave.getAttribute("data-state") === "creating") {
      setSaveState(op.saveState || "auto");
    }
    if (spacesDialog.open && spacesStatus.textContent === COPY_CREATING_CONVERSATION) {
      var listed = spacesView && spacesView.kind === "space" && spacesView.conversations;
      setSpacesStatus(creationNoticeFor(spacesView) || (listed && !listed.length ? COPY_CONVERSATIONS_EMPTY : ""));
    }
    syncSendEnabled();
    return true;
  }

  // The customer moved on (Exit Space, the dialog it was asked in dismissed, the account's content withheld): the
  // wait ends now and its outcome will never change the screen. The request stays this account's until it ends.
  function abandonCreation(op) {
    releaseCreation(op);
  }

  // A creation's outcome that arrived during an account check, now that the same account is confirmed.
  function resumeParkedCreation() {
    var op = creating;
    if (!op || !op.parked) return;
    var parked = op.parked;
    op.parked = null;
    creationStep(op, function () { presentCreation(op, parked.outcome, parked.conversation); });
  }

  function setTransitionBusy(on) {
    if (on) spacesDialog.setAttribute("aria-busy", "true");
    else spacesDialog.removeAttribute("aria-busy");
    // Marked, not disabled, so a focused control keeps its focus; the operation itself refuses a second request.
    var marked = Array.prototype.slice.call(spacesList.querySelectorAll(".spaces-item"));
    [sideTreeEl(), drawerTreeEl()].forEach(function (tree) {
      if (!tree) return;
      if (on) tree.setAttribute("aria-busy", "true");
      else tree.removeAttribute("aria-busy");
      marked = marked.concat(Array.prototype.slice.call(tree.querySelectorAll(".nav-conv")));
    });
    marked.forEach(function (item) {
      if (on) item.setAttribute("aria-disabled", "true");
      else item.removeAttribute("aria-disabled");
    });
    if (on) spacesNewSubmit.setAttribute("aria-disabled", "true");
    else spacesNewSubmit.removeAttribute("aria-disabled");
  }

  function beginTransition(origin) {
    if (transition || creationHolds()) return null;     // One at a time, a creation included.
    transition = { id: ++transitionSeq, origin: origin || "dialog" };
    setTransitionBusy(true);
    return transition;
  }

  function ownsTransition(op) {
    return !!op && transition === op;
  }

  function endTransition(op) {
    if (!ownsTransition(op)) return false;
    transition = null;
    setTransitionBusy(false);
    return true;
  }

  // Abandons the pending operation: any, or only one chosen in `origin`.
  function abandonTransition(origin) {
    if (!transition || (typeof origin === "string" && transition.origin !== origin)) return;
    var was = transition.origin;
    transition = null;
    setTransitionBusy(false);
    if (was !== "dialog") setNavStatus("");
  }

  // Whether the place a conversation was chosen in is still open.
  function originOpen(origin) {
    if (origin === "side") return sideShown();
    if (origin === "drawer") return drawerIsOpen();
    return spacesDialog.open;
  }

  // What a transition says, where it was chosen.
  function transitionStatus(origin, text) {
    if (origin === "dialog") setSpacesStatus(text);
    else setNavStatus(text);
  }

  // fresh: opened as a new conversation (an empty one reused); it starts with the account's default reasoning only if
  // the server still holds no message in it. origin: where it was chosen ("dialog" when not given).
  function openSpaceConversation(space, conversation, load, confirmed, fresh, origin) {
    origin = origin || "dialog";
    if (inFlight || transition || creationHolds() || !originOpen(origin)) return;
    if (!confirmed) {
      confirmLeavingTemporary(function () { openSpaceConversation(space, conversation, load, true, fresh, origin); });
      return;
    }
    var op = beginTransition(origin);
    if (!op) return;
    if (!load) {
      endTransition(op);
      enterSpace(space, conversation, [], null, fresh);
      return;
    }
    transitionStatus(origin, "Opening…");
    spacesRequest("GET", spaceUrl(space.id, "/conversations/" + conversation.id + "?limit=" + SPACE_MESSAGES_MAX))
      .then(function (r) {
        // An answer for an operation that is no longer the pending one (abandoned, or ended), or that arrives once the
        // place it was chosen in has closed by any route, changes nothing.
        if (!endTransition(op) || inFlight || !originOpen(origin)) return;
        // Deleted here (or being deleted) since it was asked for: an older answer never opens it (said already).
        if (deletionAsked(conversation.id)) return;
        if (destinationGone(space.id, conversation.id)) return;     // Confirmed deleted for this account (GONE).
        if (r.status !== 200 || !r.data || !Array.isArray(r.data.messages)) {
          transitionStatus(origin, origin === "dialog" ? COPY_SPACES_FAILED : COPY_NAV_OPEN_FAILED);
          return;
        }
        // The title as the server has it now (the list this came from may be older than its automatic title).
        var current = r.data.conversation;
        if (current && current.id === conversation.id && validName(current.title, SPACE_TITLE_MAX)) {
          conversation = { id: conversation.id, title: current.title };
        }
        if (origin !== "dialog") setNavStatus("");
        enterSpace(space, conversation, r.data.messages, earlierCursor(r.data.next_before_seq), fresh);
      }, function () {
        if (endTransition(op)) transitionStatus(origin, origin === "dialog" ? COPY_SPACES_FAILED : COPY_NAV_OPEN_FAILED);
      });
  }

  /* Where focus goes when the Spaces dialog is dismissed (Close, Escape): back to the control that opened it, when it
     is still on screen. Entering a conversation clears it (focus goes to the message box), so the dialog's late close
     event never takes focus away from there. */
  var spacesReturnFocus = null;

  function closeSpacesDialog() {
    abandonTransition("dialog");
    spacesView = null;
    closeSpacesMenus();
    if (spaceAsk && spaceAsk.open) spaceAsk.close();
    if (spacesDialog.open) {
      if (typeof spacesDialog.close === "function") spacesDialog.close();
      else spacesDialog.removeAttribute("open");
    }
  }

  // Dismissed by the customer (Close, Escape): a conversation being created from it is no longer waited for (it is
  // listed when confirmed, never opened), as a conversation still opening from it is abandoned.
  function dismissSpacesDialog() {
    if (creating && creating.origin === "dialog") abandonCreation(creating);
    closeSpacesDialog();
  }

  // Choosing the conversation already on screen: back to it as it is (an unsent draft stays), focus in the message box.
  function backToOpenConversation() {
    spacesReturnFocus = input;
    closeSpacesDialog();
    input.focus();
  }

  // options: {returnFocus: the control to focus when the dialog is dismissed, create: start at the new-Space field}
  function openSpacesDialog(space, options) {
    if (inFlight || accountWithheld()) return false;
    options = options || {};
    abandonTransition();                 // A conversation chosen elsewhere and still opening: the customer moved on.
    if (spacesSearchInput) spacesSearchInput.value = "";     // Each opening starts with every Space listed.
    // While a temporary conversation is on screen, the dialog says plainly that opening a Space conversation
    // replaces it (and does not save it): nothing on this screen is moved into a Space.
    var switchNote = document.getElementById("spaces-switch-note");
    if (switchNote) switchNote.hidden = !!SPACE || TURNS.length === 0;
    closeFileMenu(false);
    var active = document.activeElement;
    spacesReturnFocus = options.returnFocus || (active && active !== document.body ? active : spacesBtn);
    if (typeof spacesDialog.showModal === "function") spacesDialog.showModal();
    else spacesDialog.setAttribute("open", "");
    if (space && space.id) showSpace(space);
    else showSpacesList();
    if (options.create && !(space && space.id)) spacesNewName.focus();
    return true;
  }

  /* The search field: typing filters the list at once (no request). Escape clears a search before it closes
     the dialog; Enter opens the first match; the Down arrow moves into the list. */
  function onSpacesSearchKey(event) {
    var view = spacesView;
    if (!view || view.kind !== "spaces") return;
    if (event.key === "Escape" && spacesSearchInput.value) {
      event.preventDefault();
      event.stopPropagation();
      spacesSearchInput.value = "";
      renderSpaces(view);
    } else if (event.key === "Enter") {
      event.preventDefault();
      var first = spacesQuery() ? spacesList.querySelector(".spaces-item") : null;
      if (first) first.click();
    } else if (event.key === "ArrowDown") {
      var item = spacesList.querySelector(".spaces-item");
      if (item) {
        event.preventDefault();
        item.focus();
      }
    }
  }

  // Up and Down (and Home, End) move through a list of Spaces or conversations; Tab still works as ever.
  function onSpacesListKey(event) {
    if (!event.target || !event.target.classList || !event.target.classList.contains("spaces-item")) return;
    var items = Array.prototype.slice.call(spacesList.querySelectorAll(".spaces-item"));
    var at = items.indexOf(event.target);
    var to = event.key === "ArrowDown" ? at + 1 : event.key === "ArrowUp" ? at - 1 :
             event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 : null;
    if (to === null) return;
    event.preventDefault();
    if (to < 0) {
      if (spacesSearch && !spacesSearch.hidden) spacesSearchInput.focus();
      return;
    }
    if (to < items.length) items[to].focus();
  }

  /* A new conversation in the open Space, in one step (the Space bar's New conversation). It has no
     title yet; the Space's conversation list can name it. Always a distinct conversation, whether or not the open one
     has messages. The same creation as the Conversations dialog's (createConversation): a failure opens the Space's
     list and says so there. */
  function newConversationInSpace() {
    var open = SPACE;
    if (!open || inFlight || transition || creating || accountWithheld()) return;
    createConversation(open.space, "", "bar");
  }

  /* ---- coming back from the account pages -------------------------------------------------------------
     On a Spaces deployment only. The account pages' way back opens /app/?space=<id>&conversation=<id>, and
     their My Spaces opens /app/?spaces=open. This page only reads those, once, as exact ids (anything else
     is ignored); it never writes the address or the history, and nothing is stored in the browser. A reload
     still starts a new temporary session, as it always has: the Space is reopened only when the page was
     opened by following such a link. */
  function addressValue(name) {
    var found = new RegExp("[?&]" + name + "=([^&]*)").exec(window.location.search);
    return found ? found[1] : null;
  }

  var START = (function () {
    var none = { space: null, conversation: null, spaces: false };
    var entry = window.performance && typeof window.performance.getEntriesByType === "function"
      ? window.performance.getEntriesByType("navigation")[0] : null;
    if (entry && entry.type === "reload") return none;
    var space = addressValue("space");
    var conversation = addressValue("conversation");
    var valid = !!space && SPACE_ID_RE.test(space) && (!conversation || SPACE_ID_RE.test(conversation));
    return {
      space: valid ? space : null,
      conversation: valid && conversation ? conversation : null,
      spaces: addressValue("spaces") === "open"
    };
  })();

  // Reopens the Space (and conversation) named by the link once this account's Spaces are known. Anything
  // the server does not confirm, or anything the visitor started meanwhile, leaves the temporary conversation.
  function restoreFromAddress() {
    var sid = START.space;
    var cid = START.conversation;
    var untouched = function () { return !SPACE && !inFlight && TURNS.length === 0 && input.value === ""; };
    var giveUp = function () { /* the temporary conversation stays */ };
    spacesRequest("GET", spaceUrl(sid)).then(function (r) {
      var s = r.data && r.data.space;
      if (r.status !== 200 || !s || s.id !== sid || !validName(s.name, SPACE_NAME_MAX)) { giveUp(); return; }
      var space = { id: s.id, name: s.name };
      if (!cid) {
        if (untouched()) openSpacesDialog(space);
        return;
      }
      return spacesRequest("GET", spaceUrl(sid, "/conversations/" + cid + "?limit=" + SPACE_MESSAGES_MAX))
        .then(function (c) {
          var conv = c.data && c.data.conversation;
          if (c.status !== 200 || !conv || conv.id !== cid || !Array.isArray(c.data.messages) || !untouched()) {
            giveUp();
            return;
          }
          enterSpace(space, { id: cid, title: validName(conv.title, SPACE_TITLE_MAX) ? conv.title : null },
                     c.data.messages, earlierCursor(c.data.next_before_seq));
        });
    }).then(null, giveUp);
  }

  /* ---- the signed-in customer's account menu ---------------------------------------------------------
     The Spaces question already tells this page whether the browser is signed in (any answer but "not
     signed in" comes from an account); no other request is made for it. Then the Account link becomes a
     small menu: the account (with the way back to this Space), Billing, and Sign out. */
  var accountMenuTemplate = document.getElementById("account-menu-template");
  var accountMenu = null;

  // The account pages' address, with the open Space and conversation (two checked ids, nothing else).
  // The account page, or one of its sections at its own address (Phase 4C.3: Plan & billing is /account/billing), with
  // the way back to the open Space and conversation.
  function accountHref(section) {
    var parts = [];
    if (SPACE && SPACE_ID_RE.test(SPACE.space.id) && SPACE_ID_RE.test(SPACE.conversation.id)) {
      parts.push("space=" + SPACE.space.id, "conversation=" + SPACE.conversation.id);
    }
    return (section === "billing" ? "/account/billing" : "/account") + (parts.length ? "?" + parts.join("&") : "");
  }

  function syncAccountLinks() {
    if (accountLink) accountLink.setAttribute("href", accountHref(null));
    if (accountMenu) {
      accountMenu.querySelector("#account-menu-account").setAttribute("href", accountHref(null));
      accountMenu.querySelector("#account-menu-billing").setAttribute("href", accountHref("billing"));
    }
  }

  function signedInAnswer(r) {
    if (r.status === 200) return true;
    var code = r.data && r.data.error;
    return (r.status === 403 && code === "email_verification_required") || (r.status === 404 && code === "not_found");
  }

  function showAccountMenu() {
    if (!ACCOUNTS_OFFERED || accountMenu || !accountLink || !accountMenuTemplate || !accountMenuTemplate.content ||
        !accountMenuTemplate.content.firstElementChild) return;
    accountMenu = accountMenuTemplate.content.firstElementChild.cloneNode(true);
    accountLink.parentNode.replaceChild(accountMenu, accountLink);
    accountLink = null;
    var button = accountMenu.querySelector("#account-menu-btn");
    var list = accountMenu.querySelector("#account-menu-list");
    var signOutBtn = accountMenu.querySelector("#account-menu-sign-out");
    var setOpen = function (open) {
      list.hidden = !open;
      button.setAttribute("aria-expanded", open ? "true" : "false");
    };
    button.addEventListener("click", function () { setOpen(list.hidden); });
    accountMenu.addEventListener("keydown", function (event) {
      if (event.key !== "Escape" || list.hidden) return;
      event.preventDefault();
      setOpen(false);
      button.focus();
    });
    document.addEventListener("click", function (event) {
      if (!list.hidden && !accountMenu.contains(event.target)) setOpen(false);
    });
    accountMenu.addEventListener("focusout", function (event) {
      if (!list.hidden && event.relatedTarget && !accountMenu.contains(event.relatedTarget)) setOpen(false);
    });
    signOutBtn.addEventListener("click", function () {
      if (signOutBtn.getAttribute("aria-disabled") === "true") return;
      forgetGreeting();
      signOutBtn.setAttribute("aria-disabled", "true");
      signOutBtn.textContent = "Signing out…";
      fetch("/api/account/logout", {
        method: "POST", credentials: "same-origin", cache: "no-store", redirect: "error",
        headers: { Accept: "application/json" }
      }).then(function (res) {
        if (!res.ok) throw new Error("sign-out refused");
        withholdAccountContent();      // Nothing of the account stays on this page (nor in its back/forward copy).
        announceAuthChange();          // Confirmed: the other windows of this browser ask again.
        window.location.assign("/account/sign-in");
      }).then(null, function () {
        signOutBtn.removeAttribute("aria-disabled");
        signOutBtn.textContent = "Couldn’t sign out. Try again";
      });
    });
    syncAccountLinks();
  }

  // A server cursor for the page before the shown messages: a positive whole number, else none.
  function earlierCursor(value) {
    return typeof value === "number" && value > 0 && Math.floor(value) === value ? value : null;
  }

  // Saved messages, oldest first, as completed turns (Copy only).
  function renderSaved(messages) {
    var pending = null;
    for (var i = 0; i < messages.length; i++) {
      var m = messages[i];
      if (!m || typeof m.content !== "string") continue;
      if (m.role === "user") {
        pending = { text: m.content, row: addUserMessage(m.content) };
        if (FILES_OFFERED) markAttached(pending.row, filesFrom(m));
      } else if (m.role === "assistant" && pending) {
        var shell = addAssistantShell();
        renderAssistantText(shell, m.content, null);
        if (FILES_OFFERED) renderFiles(shell, filesFrom(m));
        addActions(shell, TURNS.length);
        TURNS.push({ user: pending.text, assistant: m.content, userRow: pending.row, row: shell.row });
        pending = null;
      }
    }
  }

  // "Show earlier messages" above the thread while the server has older ones.
  function showEarlierControl() {
    if (!SPACE || SPACE.earlier === null) return;
    var row = document.createElement("div");
    row.className = "spaces-earlier-row";
    row.appendChild(spacesButton("Show earlier messages", "spaces-earlier", loadEarlier));
    thread.insertBefore(row, thread.firstChild);
  }

  /* The page before the oldest shown message, placed above it. The thread is drawn again from what was
     saved (the earlier page, then every turn on screen), so each turn keeps its own Copy. */
  function loadEarlier(event) {
    var open = SPACE;
    if (!open || open.earlier === null || inFlight) return;
    var button = event && event.currentTarget;
    if (button) button.disabled = true;
    spacesRequest("GET", spaceUrl(open.space.id, "/conversations/" + open.conversation.id +
                  "?limit=" + SPACE_MESSAGES_MAX + "&before_seq=" + open.earlier)).then(function (r) {
      if (SPACE !== open || inFlight) return;
      if (r.status !== 200 || !r.data || !Array.isArray(r.data.messages)) {
        if (button) {
          button.disabled = false;
          button.textContent = "Couldn’t load earlier messages. Try again";
        }
        return;
      }
      var shown = [];
      TURNS.forEach(function (t) {
        shown.push({ role: "user", content: t.user });
        shown.push({ role: "assistant", content: t.assistant });
      });
      discardFailedExchange();
      TURNS.length = 0;
      while (thread.firstChild) thread.removeChild(thread.firstChild);
      open.earlier = earlierCursor(r.data.next_before_seq);
      stickToBottom = false;              // Reading back: drawing the thread must not jump to its end,
      renderSaved(r.data.messages.concat(shown));
      showEarlierControl();
      window.requestAnimationFrame(function () {   // and the earlier messages are what is shown.
        if (SPACE === open) conversation.scrollTop = 0;
      });
    }, function () {
      if (button && SPACE === open) button.disabled = false;
    });
  }

  /* Opening a Space conversation replaces the temporary conversation on screen, which can't be reopened afterwards.
     While one is on screen the customer confirms first, in a dialog whose default is Cancel; Cancel keeps the
     conversation, the draft, attached files and a chosen file format exactly as they are, and nothing is moved into
     the Space. Confirming keeps the typed draft; enterSpace() clears the attachments and the format from the message
     box (the files stay in the account). A draft alone is not asked about: it stays in the message box either way
     and is sent only if the customer presses Send. */
  var leaveDialog = document.getElementById("leave-dialog");
  var leaveConfirm = document.getElementById("leave-dialog-confirm");
  var leaveCancel = document.getElementById("leave-dialog-cancel");
  var leavePending = null;

  function hasConversationOnScreen() {
    return TURNS.length > 0 || !!failedExchange || !!thread.querySelector(".msg");
  }

  /* What opening a Space conversation would discard (enterSpace): the temporary conversation on screen, and the
     composer's selections -- attached files and a chosen document format -- which it clears from the message box.
     Typed text is kept, so a draft alone needs no confirmation. */
  function hasTemporaryConversation() {
    return !SPACE && (hasConversationOnScreen() || ATTACHED.length > 0 || !!FILE_FORMAT);
  }

  // The confirmation says exactly what this transition will do with what is on screen now.
  function describeLeaving() {
    var parts = [];
    if (hasConversationOnScreen()) {
      parts.push("Opening a Space conversation replaces the temporary conversation on this screen. It isn’t moved " +
                 "into the Space or saved, and it can’t be reopened.");
    }
    var cleared = [];
    if (ATTACHED.length === 1) cleared.push("your attached file");
    else if (ATTACHED.length > 1) cleared.push("your " + ATTACHED.length + " attached files");
    if (FILE_FORMAT) cleared.push("the " + FILE_FORMATS[FILE_FORMAT].name + " format you chose");
    if (cleared.length) {
      var list = cleared.join(" and ");
      parts.push(list.charAt(0).toUpperCase() + list.slice(1) + " will be cleared from the message box. " +
                 "Files already in your account aren’t deleted.");
    }
    if (input.value.trim()) parts.push("The text you’ve typed stays in the message box.");
    return {
      title: hasConversationOnScreen() ? "Leave this temporary conversation?" : "Clear your file selections?",
      text: parts.join(" ")
    };
  }

  function confirmLeavingTemporary(proceed) {
    if (transition) return;
    if (!hasTemporaryConversation()) { proceed(); return; }
    var leaving = describeLeaving();
    var leaveTitle = document.getElementById("leave-dialog-title");
    var leaveText = document.getElementById("leave-dialog-text");
    if (leaveTitle) leaveTitle.textContent = leaving.title;
    if (leaveText) leaveText.textContent = leaving.text;
    if (leaveDialog && leaveConfirm && leaveCancel && typeof leaveDialog.showModal === "function") {
      try {
        leavePending = proceed;
        if (!leaveDialog.open) leaveDialog.showModal();
        leaveCancel.focus();   // the safe choice has focus first
        return;
      } catch (e) {
        leavePending = null;   // Fall through to the browser's own confirmation.
      }
    }
    if (window.confirm(leaving.title + " " + leaving.text)) proceed();
  }

  if (leaveDialog && leaveConfirm && leaveCancel) {
    // Only a confirmation made while the dialog is open proceeds, and only once.
    leaveConfirm.addEventListener("click", function () {
      if (!leaveDialog.open) return;
      var proceed = leavePending;
      leavePending = null;
      leaveDialog.close();
      if (proceed) proceed();
    });
    leaveCancel.addEventListener("click", function () {
      leavePending = null;
      if (leaveDialog.open) leaveDialog.close();
    });
    // Escape, or any other way the dialog closes, is Cancel. The close event arrives after close() returns: one that
    // arrives once the dialog has been opened again (a new question) leaves that question's answer alone.
    leaveDialog.addEventListener("close", function () { if (!leaveDialog.open) leavePending = null; });
  }

  // fresh: a conversation started as new (created, or an empty one reused). Any other is an existing conversation:
  // the reasoning selection stays as it is.
  function enterSpace(space, conversation, messages, earlier, fresh) {
    var restore = SPACE ? SPACE.restore : {
      picker: modePicker ? modePicker.hidden : null
    };
    SPACE = null;
    startNewConversation();          // The temporary conversation leaves the screen (as New conversation).
    if (fresh && !(messages && messages.length)) conversationModeFromAccount();
    else keepConversationMode();
    SPACE = { space: space, conversation: conversation, restore: restore, earlier: earlier || null };
    // A deleted conversation's notice (leaveGoneConversation) no longer speaks of what is on screen.
    if (handoffNotice && !handoffNotice.hidden && handoffNoticeText.textContent === COPY_CONVERSATION_GONE) {
      hideHandoffNotice();
    }
    showSpaceBarNames();
    spaceBar.hidden = false;
    if (sessionStatus) sessionStatus.hidden = true;
    if (eraseBtn) eraseBtn.hidden = true;
    // Attachments and a chosen format belong to the conversation they were chosen in: none crosses over.
    closeFileMenu(false);
    setFileFormat(null);
    clearAttached();
    showAttachStatus("");

    renderSaved(messages);
    // What is on screen came from the server: saved. An empty conversation has nothing to save yet.
    setSaveState(TURNS.length ? "saved" : "auto");
    showEarlierControl();
    // Focus goes to the message box: neither the Spaces dialog's nor the drawer's late close event takes it back.
    spacesReturnFocus = null;
    closeSpacesDialog();
    closeDrawer(false);
    navEnter(space, conversation, !!fresh && !(messages && messages.length));
    syncAccountLinks();
    stickToBottom = true;
    scrollToBottom(true);
    input.focus();
  }

  function leaveSpace() {
    if (!SPACE || inFlight || accountWithheld()) return;   // Nothing changes while the account is being confirmed.
    abandonTransition();             // A conversation chosen in My Spaces and still opening is not entered afterwards.
    if (creating) abandonCreation(creating);   // Nor is one still being created (it stays in its Space).
    var restore = SPACE.restore;
    SPACE = null;
    spaceBar.hidden = true;
    showSpaceBarNames();
    setSaveState("auto");
    if (sessionStatus) sessionStatus.hidden = false;
    if (eraseBtn) eraseBtn.hidden = false;
    if (modePicker && restore.picker !== null) modePicker.hidden = restore.picker;
    closeFileMenu(false);
    setFileFormat(null);
    clearAttached();
    startNewConversation();
    conversationModeFromAccount();     // A new temporary conversation.
    syncAccountLinks();
    renderNav();
  }

  function requestSpaceReply(exchange) {
    var open = SPACE;
    exchange.epoch = conversationEpoch;
    activeExchange = exchange;
    // The idempotency key: the same for every retry of this message, new for the next one.
    if (!exchange.requestId) exchange.requestId = newRequestId();
    // The reasoning mode chosen when the message was first sent; a retry keeps it with its key.
    if (exchange.mode === undefined) exchange.mode = reasoningMode;
    // Likewise the response length (Phase 4C.3): fixed at the first send, so a retry with its key is the same request.
    if (exchange.length === undefined) exchange.length = responseLengthToSend();
    var spaceBody = { message: exchange.text, client_request_id: exchange.requestId };
    if (exchange.mode) spaceBody.reasoning_mode = exchange.mode;
    if (exchange.length) spaceBody.response_length = exchange.length;
    // Attachments and a chosen format go with this message, and with every retry of it (same key, same files).
    if (exchange.fileIds === undefined) exchange.fileIds = ATTACHED.map(function (f) { return f.id; });
    if (exchange.fileIds.length) spaceBody.file_ids = exchange.fileIds;
    if (exchange.fileFormat) spaceBody.file_format = exchange.fileFormat;
    setBusy(true);
    setSaveState("working");
    clearActions(exchange.shell);
    setThinking(exchange.shell);
    controller = new AbortController();
    var stale = function () { return exchange.epoch !== conversationEpoch || SPACE !== open; };

    exchange.authAsked = authGeneration;
    exchange.accountQuestion = accountAsked;
    exchange.expected = expectedAccount();        // Named in the request just below (same value).
    return fetch(spaceUrl(open.space.id, "/conversations/" + open.conversation.id + "/messages"), {
      method: "POST",
      headers: boundHeaders({ "Content-Type": "application/json" }, expectedAccount()),
      body: JSON.stringify(spaceBody),
      signal: controller.signal
    })
      .then(function (res) {
        if (stale()) return;
        if (boundAccountRefused(res.status, exchange.expected) && exchange.authAsked === authGeneration &&
            exchange.accountQuestion === accountAsked) {
          // Signed out (or ended) elsewhere, decided by the status before the body: nothing saved, nothing re-sent.
          accountChanged();
          return;
        }
        return res.text().then(function (body) {
          if (stale()) return;
          var data = parseJson(body);
          var lost = accountLostAnswer(res.status, data, exchange.expected);
          if (lost && exchange.authAsked === authGeneration && exchange.accountQuestion === accountAsked) {
            // Not this page's account any more (another account, or signed out elsewhere): nothing was saved,
            // nothing is re-sent. (A refusal overtaken by a newer account question only fails, below: that
            // question's answer decides.)
            accountChanged();
            return;
          }
          if (!res.ok) {
            setSaveState(unconfirmedSaveState(exchange, res.status, data));
            failExchange(exchange, lost ? ERROR_OUTCOMES.account_changed : outcomeForResponse(res.status, data));
            return;
          }
          var saved = data && data.assistant_message;
          var reply = saved && typeof saved.content === "string" ? saved.content : "";
          var named = data && data.conversation;
          if (named && named.id === open.conversation.id && validName(named.title, SPACE_TITLE_MAX) &&
              named.title !== open.conversation.title) {
            open.conversation.title = named.title;
            showSpaceBarNames();
            navRenameConversation(open.space.id, open.conversation.id, named.title);
          }
          if ((data && typeof data.error === "string") || !reply.trim()) {
            setSaveState(unconfirmedSaveState(exchange, null, null));
            failExchange(exchange, OUTCOME_INCOMPLETE);
            return;
          }
          completeExchange(exchange, reply, null, null, FILES_OFFERED ? filesFrom(saved) : []);
          if (FILES_OFFERED && exchange.outcome === null) renderFileNotice(exchange.shell, fileNoticeFrom(res));
          // Saved only as the server confirmed it: both stored rows came back, and the answer is on screen.
          if (exchangeStored(data) && failedExchange !== exchange) {
            exchange.saveUnknown = false;
            setSaveState("saved");
          } else {
            setSaveState(unconfirmedSaveState(exchange, null, null));
          }
        }, function (err) {
          if (stale()) return;
          setSaveState(unconfirmedSaveState(exchange, null, null));
          failExchange(exchange, isAbort(err) ? OUTCOME_STOPPED : OUTCOME_INCOMPLETE);
        });
      }, function (err) {
        // Stopping does not stop the server from saving; a retry with the same key shows what it saved.
        if (stale()) return;
        setSaveState(unconfirmedSaveState(exchange, null, null));
        failExchange(exchange, isAbort(err) ? OUTCOME_STOPPED : OUTCOME_UNREACHABLE);
      })
      .then(null, function () {
        if (stale()) return;
        setSaveState(unconfirmedSaveState(exchange, null, null));
        failExchange(exchange, OUTCOME_INCOMPLETE);
      })
      .then(function () {
        if (exchange.epoch !== conversationEpoch) return;
        controller = null;
        setBusy(false);
        autoGrow();
        leaveGoneConversation();     // Deleted while it was being answered: left now that the request has ended.
      });
  }

  /* ---- My Spaces: the wide screen's side panel and the phone's drawer (Phase 5 navigation) ----------------------
     Shown only to an account that may use Spaces (the Spaces question's answer). It lists the account's Spaces and,
     under each one opened, its conversations. Choosing a conversation opens it exactly as the Spaces dialog does
     (openSpaceConversation: the same confirmation over a temporary conversation, the same one-at-a-time transition,
     the same read); Manage Space and New Space open the Spaces dialog, where every change is made as before.
       * It reads only while it is on screen: the side panel on a wide screen while it is shown, the drawer while it is
         open. (Nothing is read for a page that never shows it.)
       * Everything in it is the account's content: hidden while the account is being confirmed (app.css), and
         forgotten (navReset) whenever the page withholds the account's content; read again for the same account.
       * Hiding the panel, or closing the drawer, only hides it: the Space, the conversation, the draft, the
         attachments, the chosen format, the reasoning mode and the reading position all stay as they are. A
         conversation still opening from it is abandoned instead (abandonTransition).
     Names are only ever set as text. */
  var spacesSide = document.getElementById("spaces-side");
  var sideToggle = document.getElementById("spaces-side-toggle");
  var sideToggleText = document.getElementById("spaces-side-toggle-text");
  var sidePanel = document.getElementById("spaces-side-panel");
  var sideStatus = document.getElementById("spaces-side-status");
  var sideNew = document.getElementById("spaces-side-new");
  var spacesDrawer = document.getElementById("spaces-drawer");
  var drawerCloseBtn = document.getElementById("spaces-drawer-close");
  var drawerStatus = document.getElementById("spaces-drawer-status");
  var drawerNew = document.getElementById("spaces-drawer-new");
  var drawerPlan = document.getElementById("spaces-drawer-plan");
  var drawerPlanText = document.getElementById("spaces-drawer-plan-text");
  var drawerUpgrade = document.getElementById("spaces-drawer-upgrade");
  var navMenuTemplate = document.getElementById("nav-menu-template");
  var navMenuBtn = null;
  var NAV_WIDE = typeof window.matchMedia === "function" ? window.matchMedia("(min-width: 1024px)") : null;
  var navOn = false;          // This account may use Spaces.
  var sideOpen = true;        // The side panel is shown (wide screens); not remembered across pages.
  var NAV = null;             // {spaces, loading, failed, expanded: {id: true}, convs: {id: {list, next, loading, failed, stale}}}
  var drawerFocusBack = false;
  var COPY_NAV_OPEN_FAILED = "Kalillac couldn't open that conversation. Please try again.";
  var COPY_NAV_LOAD_FAILED = "Kalillac couldn't load your Spaces.";
  var COPY_NAV_BUSY = "Available once Kalillac has finished answering.";
  var COPY_NAV_EMPTY = "No Spaces yet. Choose New Space to create your first one.";

  function sideTreeEl() { return document.getElementById("spaces-side-tree"); }
  function drawerTreeEl() { return document.getElementById("spaces-drawer-tree"); }
  function navWide() { return !NAV_WIDE || NAV_WIDE.matches; }
  function drawerIsOpen() { return !!spacesDrawer && spacesDrawer.open; }
  function sideShown() { return navOn && !!spacesSide && navWide() && sideOpen && !accountWithheld(); }
  function navShown() { return sideShown() || drawerIsOpen(); }

  function setNavStatus(text, retry) {
    [sideStatus, drawerStatus].forEach(function (el) {
      if (!el) return;
      while (el.firstChild) el.removeChild(el.firstChild);
      if (!text) return;
      el.appendChild(document.createTextNode(text));
      if (retry) {
        el.appendChild(document.createTextNode(" "));
        el.appendChild(spacesButton("Try again", "nav-retry", function () { navLoad(true); }));
      }
    });
  }

  // Everything My Spaces knew is forgotten, and any answer still on its way is dropped.
  function navReset() {
    NAV = null;
    setNavStatus("");
    renderNav();
  }

  function navModel() {
    if (!NAV) NAV = { spaces: null, loading: false, failed: false, expanded: {}, convs: {} };
    return NAV;
  }

  // The account's Spaces (force: read again even when known). Only while My Spaces is on screen.
  function navLoad(force) {
    if (!navOn || accountWithheld() || !navShown()) return;
    var model = navModel();
    if (model.loading || (model.spaces && !force && !navCountsUnsure(model))) return;
    model.loading = true;
    model.failed = false;
    if (!model.spaces) setNavStatus("Loading…");
    var asked = createdSeq;
    var countAsked = ++countClock;
    loadSpaces({ priority: "low" }, null, [], 0).then(function (found) {
      if (NAV !== model) return;
      model.loading = false;
      var countAnswered = ++countClock;
      if (found) found.forEach(function (s) { s.counted = { asked: countAsked, answered: countAnswered, unsure: false }; });
      // Read before a conversation this page created was confirmed, or a deletion it asked for ended: its counts may
      // or may not include it, so they are not applied; they are read again (each request ends once, so this ends).
      var endedSince = DELETED.some(function (gone) { return gone.ended > countAsked; });
      if (found && (createdSeq !== asked || endedSince)) {
        navLoad(true);
        if (model.loading) return;
      }
      if (!found) {
        model.failed = true;
        setNavStatus(COPY_NAV_LOAD_FAILED, true);
        renderNav();
        return;
      }
      model.spaces = found;
      var known = {};
      found.forEach(function (s) { known[s.id] = true; });
      Object.keys(model.expanded).forEach(function (id) { if (!known[id]) delete model.expanded[id]; });
      Object.keys(model.convs).forEach(function (id) {
        if (!known[id]) delete model.convs[id];
        else model.convs[id].stale = true;
      });
      if (SPACE && known[SPACE.space.id]) model.expanded[SPACE.space.id] = true;
      setNavStatus(found.length ? "" : COPY_NAV_EMPTY);
      Object.keys(model.expanded).forEach(function (id) { navLoadConversations(id, false); });
      renderNav();
    }, function () {
      if (NAV !== model) return;
      model.loading = false;
      model.failed = true;
      setNavStatus(COPY_NAV_LOAD_FAILED, true);
      renderNav();
    });
  }

  // One Space's conversations (more: the next page, after those shown). Only while My Spaces is on screen.
  function navLoadConversations(spaceId, more) {
    var model = NAV;
    if (!model || !navShown() || accountWithheld()) return;
    var entry = model.convs[spaceId];
    if (!entry) entry = model.convs[spaceId] = { list: null, next: null, loading: false, failed: false, stale: false };
    if (entry.loading || (more && !entry.next) || (!more && entry.list && !entry.stale)) return;
    entry.loading = true;
    entry.failed = false;
    var url = spaceUrl(spaceId, "/conversations?limit=" + SPACE_PAGE_MAX + (more ? "&cursor=" + entry.next : ""));
    var asked = createdSeq;
    spacesRequest("GET", url, undefined, "low").then(function (r) {
      if (NAV !== model || model.convs[spaceId] !== entry) return;
      entry.loading = false;
      var page = { conversations: more && entry.list ? entry.list.slice() : [] };
      if (!readConversations(page, r)) {
        entry.failed = true;
        renderNav();
        return;
      }
      // Read before a conversation this page created was confirmed: it is still listed (the list is older than it).
      entry.list = more ? page.conversations : withCreated(spaceId, asked, page.conversations);
      entry.next = page.nextCursor;
      entry.stale = false;
      renderNav();
    }, function () {
      if (NAV !== model || model.convs[spaceId] !== entry) return;
      entry.loading = false;
      entry.failed = true;
      renderNav();
    });
    renderNav();
  }

  function navSpace(id) {
    return NAV && NAV.spaces ? NAV.spaces.filter(function (s) { return s.id === id; })[0] || null : null;
  }

  /* A Space's conversation count: the length of its list once the whole list is read; otherwise the count the
     Spaces read gave (the server's total then), plus every conversation this page created, less every one it deleted,
     whose request was sent after that read was answered (so not in it). A request that ended before the read was
     asked is in it already. A count whose read overlapped a confirmed request, or that a deletion not known to have
     been made may have changed, may or may not include it: it is not shown (null) until the Spaces are read again,
     never guessed. A conversation created and then deleted here is added once and taken away once. */
  function navCount(space) {
    if (deletionUnknownIn(space.id)) return null;     // Not known whether a deletion was made: no count, whole list or not.
    var entry = NAV && NAV.convs[space.id];
    if (entry && entry.list && !entry.next && !entry.stale) return entry.list.length;
    var n = space.conversation_count;
    if (!(typeof n === "number" && n >= 0 && Math.floor(n) === n)) return null;
    var counted = space.counted;
    if (!counted) return n;
    var unsure = counted.unsure;
    CREATED.forEach(function (made) {
      if (made.spaceId !== space.id) return;
      if (made.sent > counted.answered) n += 1;
      else if (made.confirmed > counted.asked) unsure = true;
    });
    // This account's creation not yet confirmed either way: a deletion since may be of the conversation it creates
    // (found in a list before its answer), so that deletion's count waits for its answer. Whenever the creation was
    // sent: a read asked or answered after it may or may not have counted that conversation, so the deletion cannot
    // be taken away from its count either.
    var awaited = earlierCreation();
    awaited = !!awaited && awaited.space.id === space.id;
    DELETED.forEach(function (gone) {
      if (gone.spaceId !== space.id || !gone.ended || gone.deleted !== true) return;
      if (gone.ended < counted.asked) return;
      if (awaited) unsure = true;
      if (gone.deleted && gone.sent > counted.answered) n -= 1;
      else unsure = true;
    });
    if (n < 0) unsure = true;
    return unsure ? null : n;
  }

  // A creation confirmed or a deletion ended now (certain: it was made, and confirmed). A count read after its request
  // was sent may or may not include it, and one a deletion not known to have been made may have changed may be out of
  // date: the Spaces are read again (now, if My Spaces is shown, or the next time it is).
  function navCountChanged(spaceId, sent, certain) {
    var s = navSpace(spaceId);
    if (!s || !s.counted || (certain && sent > s.counted.answered)) return;
    s.counted.unsure = true;
    navLoad(true);
    renderNav();                      // Hidden at once, not only when something else redraws My Spaces.
  }

  function navCountsUnsure(model) {
    return !!model.spaces && model.spaces.some(function (s) { return !!s.counted && s.counted.unsure; });
  }

  // ---- what this page changed itself, shown at once (no request) ----
  function navAddSpace(space) {
    if (!NAV || !NAV.spaces || navSpace(space.id)) return;
    var now = ++countClock;           // Created just now: none of its conversations exists yet.
    NAV.spaces.unshift({ id: space.id, name: space.name, conversation_count: 0,
                         counted: { asked: now, answered: now, unsure: false } });
    NAV.convs[space.id] = { list: [], next: null, loading: false, failed: false, stale: false };
    setNavStatus("");
    renderNav();
  }

  function navRenameSpace(id, name) {
    var s = navSpace(id);
    if (!s) return;
    s.name = name;
    renderNav();
  }

  function navRemoveSpace(id) {
    CREATED = CREATED.filter(function (made) { return made.spaceId !== id; });
    DELETED = DELETED.filter(function (gone) { return gone.spaceId !== id; });
    var uncertain = earlierCreation();
    if (uncertain && uncertain.outcome === "uncertain" && uncertain.space.id === id) delete CREATIONS[uncertain.account];
    if (!NAV || !NAV.spaces) return;
    NAV.spaces = NAV.spaces.filter(function (s) { return s.id !== id; });
    delete NAV.expanded[id];
    delete NAV.convs[id];
    if (!NAV.spaces.length) setNavStatus(COPY_NAV_EMPTY);
    renderNav();
  }

  function navRenameConversation(spaceId, id, title) {
    CREATED.forEach(function (made) { if (made.id === id) made.title = title; });
    var entry = NAV && NAV.convs[spaceId];
    if (!entry || !entry.list) return;
    entry.list.forEach(function (c) { if (c.id === id) c.title = title; });
    renderNav();
  }

  // A deletion the server confirmed: the conversation leaves its Space's list. Its count is derived (navCount, from
  // DELETED), never lowered here: a count read after the deletion already left it out.
  function navRemoveConversation(spaceId, id) {
    var entry = NAV && NAV.convs[spaceId];
    if (entry && entry.list) entry.list = entry.list.filter(function (c) { return c.id !== id; });
    renderNav();
  }

  // A conversation entered (from anywhere): its Space opens in the list, and it is marked as the one on screen.
  function navEnter(space, conversation, created) {
    if (!NAV || !NAV.spaces) { renderNav(); return; }
    var s = navSpace(space.id);
    if (!s) {
      s = { id: space.id, name: space.name, conversation_count: null };
      NAV.spaces.unshift(s);
      setNavStatus("");
    }
    s.name = space.name;
    NAV.expanded[space.id] = true;
    var entry = NAV.convs[space.id];
    if (entry && entry.list) {
      var listed = entry.list.some(function (c) { return c.id === conversation.id; });
      // A conversation created here is counted from CREATED (navCount), whether or not its list was read yet.
      if (!listed) entry.list.unshift({ id: conversation.id, title: conversation.title, message_count: created ? 0 : null });
    } else {
      navLoadConversations(space.id, false);
    }
    renderNav();
  }

  // A conversation this page created but did not enter (the customer moved on): listed in its Space, not marked.
  function navCreated(space, conversation) {
    var entry = NAV && NAV.convs[space.id];
    if (entry && entry.list && !entry.list.some(function (c) { return c.id === conversation.id; })) {
      entry.list.unshift({ id: conversation.id, title: conversation.title, message_count: 0 });   // Counted: navCount.
    }
    renderNav();
  }

  // A creation whose outcome is uncertain: the Space's conversations are read again (when shown), to list it if it exists.
  function navRefreshSpace(spaceId) {
    var entry = NAV && NAV.convs[spaceId];
    if (!entry || entry.loading) return;
    entry.stale = true;
    navLoadConversations(spaceId, false);
  }

  // ---- drawing ----
  function navNote(text, retry) {
    var li = document.createElement("li");
    li.className = "nav-note";
    li.appendChild(document.createTextNode(text));
    if (retry) {
      li.appendChild(document.createTextNode(" "));
      li.appendChild(retry);
    }
    return li;
  }

  function navSpaceItem(space, where) {
    var li = document.createElement("li");
    li.className = "nav-space";
    var expanded = !!NAV.expanded[space.id];
    var current = !!SPACE && SPACE.space.id === space.id;
    var toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "nav-space-toggle" + (current ? " is-current" : "");
    toggle.setAttribute("aria-expanded", expanded ? "true" : "false");
    var groupId = "nav-" + where + "-" + space.id;
    toggle.setAttribute("aria-controls", groupId);
    toggle.setAttribute("data-nav-key", "s:" + space.id);
    toggle.appendChild(spaceIcon("chevron", "nav-chevron"));
    toggle.appendChild(spaceIcon("folder", "nav-folder"));
    var name = document.createElement("span");
    name.className = "nav-name";
    name.textContent = space.name;
    toggle.appendChild(name);
    var count = navCount(space);
    if (count !== null) {
      var badge = document.createElement("span");
      badge.className = "nav-count";
      badge.setAttribute("aria-hidden", "true");
      badge.textContent = String(count);
      toggle.appendChild(badge);
      var countText = document.createElement("span");
      countText.className = "sr-only";
      countText.textContent = ", " + countLabel(count, "conversation", "conversations");
      toggle.appendChild(countText);
    }
    if (current) {
      var currentText = document.createElement("span");
      currentText.className = "sr-only";
      currentText.textContent = ", open now";
      toggle.appendChild(currentText);
    }
    toggle.addEventListener("click", function () { navToggleSpace(space.id); });
    li.appendChild(toggle);

    var group = document.createElement("ul");
    group.className = "nav-convs";
    group.id = groupId;
    group.hidden = !expanded;
    if (expanded) {
      var entry = NAV.convs[space.id];
      if (!entry || (!entry.list && !entry.failed)) {
        group.appendChild(navNote("Loading…"));
      } else if (!entry.list) {
        var retry = spacesButton("Try again", "nav-retry", function () { navLoadConversations(space.id, false); });
        retry.setAttribute("data-nav-key", "r:" + space.id);
        group.appendChild(navNote("Couldn’t load its conversations.", retry));
      } else {
        if (!entry.list.length) group.appendChild(navNote("No conversations yet."));
        entry.list.forEach(function (c) {
          var row = document.createElement("li");
          var button = document.createElement("button");
          button.type = "button";
          var on = current && SPACE.conversation.id === c.id;
          button.className = "nav-conv" + (on ? " is-current" : "");
          if (on) button.setAttribute("aria-current", "true");
          if (transition) button.setAttribute("aria-disabled", "true");
          button.setAttribute("data-nav-key", "c:" + space.id + ":" + c.id);
          button.appendChild(spaceIcon("chat", "nav-chat"));
          var title = document.createElement("span");
          title.className = "nav-name";
          title.textContent = c.title || "Untitled conversation";
          button.appendChild(title);
          button.addEventListener("click", function () { navChoose(space, c, where); });
          row.appendChild(button);
          group.appendChild(row);
        });
        if (entry.next) {
          var moreRow = document.createElement("li");
          var more = spacesButton(entry.loading ? "Loading…" : "Show more conversations", "nav-more", function () {
            navLoadConversations(space.id, true);
          });
          more.disabled = entry.loading;
          more.setAttribute("data-nav-key", "m:" + space.id);
          moreRow.appendChild(more);
          group.appendChild(moreRow);
        }
        if (entry.failed) {
          var again = spacesButton("Try again", "nav-retry", function () { navLoadConversations(space.id, !!entry.next); });
          again.setAttribute("data-nav-key", "r:" + space.id);
          group.appendChild(navNote("Couldn’t load more conversations.", again));
        }
      }
      // A deletion not known to have been made, whose conversation could not be read: Try again reads it and this
      // list again (never the deletion); the count stays hidden meanwhile.
      if (deletionCheckFailedIn(space.id)) {
        var check = spacesButton("Try again", "nav-retry", function () {
          reconcileDeletionsIn(space.id);
          navRefreshSpace(space.id);
        });
        check.setAttribute("data-nav-key", "d:" + space.id);
        group.appendChild(navNote("Couldn’t confirm a deletion.", check));
      }
      var manageRow = document.createElement("li");
      var manage = document.createElement("button");
      manage.type = "button";
      manage.className = "nav-manage";
      manage.setAttribute("aria-haspopup", "dialog");
      manage.setAttribute("data-nav-key", "g:" + space.id);
      manage.appendChild(spaceIcon("manage", "nav-manage-icon"));
      manage.appendChild(document.createTextNode("Manage Space"));
      var manageName = document.createElement("span");
      manageName.className = "sr-only";
      manageName.textContent = ": " + space.name;
      manage.appendChild(manageName);
      manage.addEventListener("click", function () { navManage(space, where, manage); });
      manageRow.appendChild(manage);
      group.appendChild(manageRow);
    }
    li.appendChild(group);
    return li;
  }

  function renderNavInto(tree, where, shown) {
    if (!tree) return;
    var active = document.activeElement;
    var key = active && tree.contains(active) ? active.getAttribute("data-nav-key") : null;
    while (tree.firstChild) tree.removeChild(tree.firstChild);
    if (!shown || !NAV || !NAV.spaces) return;
    NAV.spaces.forEach(function (space) { tree.appendChild(navSpaceItem(space, where)); });
    if (!key) return;
    // Focus stays where it was: the same control drawn again, or else its Space.
    var again = tree.querySelector('[data-nav-key="' + key + '"]') ||
      tree.querySelector('[data-nav-key="s:' + key.split(":")[1] + '"]');
    if (again) again.focus({ preventScroll: true });
  }

  function renderNav() {
    renderNavInto(sideTreeEl(), "side", sideShown());
    renderNavInto(drawerTreeEl(), "drawer", drawerIsOpen());
  }

  // ---- what the customer does in it ----
  function navToggleSpace(id) {
    if (!NAV || accountWithheld()) return;
    NAV.expanded[id] = !NAV.expanded[id];
    if (NAV.expanded[id]) navLoadConversations(id, false);
    renderNav();
  }

  function navChoose(space, c, where) {
    if (accountWithheld() || !originOpen(where)) return;
    if (SPACE && SPACE.space.id === space.id && SPACE.conversation.id === c.id) {
      // Already on screen: back to it as it is.
      if (where === "drawer") closeDrawer(false);
      input.focus();
      return;
    }
    if (inFlight) { setNavStatus(COPY_NAV_BUSY); return; }
    if (transition || creationHolds()) return;   // One at a time (a creation included): the list is marked busy meanwhile.
    setNavStatus("");
    openSpaceConversation({ id: space.id, name: space.name }, { id: c.id, title: c.title }, true, false, false, where);
  }

  function navManage(space, where, opener) {
    if (accountWithheld()) return;
    if (inFlight) { setNavStatus(COPY_NAV_BUSY); return; }
    if (where === "drawer") closeDrawer(false);
    openSpacesDialog({ id: space.id, name: space.name }, { returnFocus: where === "drawer" ? navMenuBtn : opener });
  }

  function navNewSpace(where) {
    if (accountWithheld()) return;
    if (inFlight) { setNavStatus(COPY_NAV_BUSY); return; }
    if (where === "drawer") closeDrawer(false);
    openSpacesDialog(null, { create: true, returnFocus: where === "drawer" ? navMenuBtn : sideNew });
  }

  // ---- the side panel ----
  function syncSide() {
    if (!spacesSide) return;
    spacesSide.hidden = !navOn;
    spacesSide.setAttribute("data-open", sideOpen ? "true" : "false");
    if (sidePanel) sidePanel.hidden = !sideOpen;
    if (sideToggle) {
      var label = sideOpen ? "Hide My Spaces" : "Show My Spaces";
      sideToggle.setAttribute("aria-expanded", sideOpen ? "true" : "false");
      sideToggle.title = label;
      if (sideToggleText) sideToggleText.textContent = label;
    }
  }

  /* Hiding or showing the panel widens or narrows the conversation's column, and the text reflows: the reading position
     is kept -- the end stays in view when the customer was at the end, else the first message in view keeps its place. */
  function keepReadingPosition(change) {
    var atEnd = atBottom();
    var top = conversation.getBoundingClientRect().top;
    var anchor = null, offset = 0;
    if (!atEnd) {
      var rows = thread.querySelectorAll(".msg");
      for (var i = 0; i < rows.length; i++) {
        var box = rows[i].getBoundingClientRect();
        if (box.bottom > top) { anchor = rows[i]; offset = box.top - top; break; }
      }
    }
    var before = conversation.scrollTop;
    change();
    var to = atEnd ? conversation.scrollHeight - conversation.clientHeight
      : anchor ? before + (anchor.getBoundingClientRect().top - conversation.getBoundingClientRect().top) - offset : before;
    to = Math.max(0, Math.round(to));
    if (to === Math.round(conversation.scrollTop)) return;
    // At once, not animated (the column's own smooth scrolling is for the customer's scrolling).
    if (typeof conversation.scrollTo === "function") conversation.scrollTo({ top: to, behavior: "instant" });
    else conversation.scrollTop = to;
  }

  function setSideOpen(open) {
    sideOpen = !!open;
    if (!sideOpen) abandonTransition("side");
    keepReadingPosition(syncSide);
    if (sideOpen) navLoad(true);
    renderNav();
  }

  // ---- the drawer ----
  function renderDrawerPlan() {
    if (!drawerPlan || !drawerPlanText) return;
    var known = PLAN_TIER === "free" || PLAN_TIER === "paid";
    drawerPlan.hidden = !known;
    drawerPlanText.textContent = PLAN_TIER === "paid" ? "Your plan: Kalillac Premium" : known ? "Your plan: Free" : "";
    if (drawerUpgrade) drawerUpgrade.hidden = PLAN_TIER !== "free";
  }

  // The drawer's logo: the header's own, copied the first time the drawer opens (the page loads nothing more for it);
  // the wordmark when the logo did not load.
  function drawerBrand() {
    var slot = document.getElementById("spaces-drawer-brand");
    if (!slot || slot.firstChild) return;
    var logo = document.getElementById("brand-logo");
    if (logo && !logo.hidden && logo.complete && logo.naturalWidth) {
      var copy = logo.cloneNode(false);
      copy.removeAttribute("id");
      copy.alt = "";
      copy.className = "drawer-logo";
      slot.appendChild(copy);
    } else {
      slot.textContent = "Kalillac AI";
    }
  }

  function openDrawer() {
    if (!spacesDrawer || drawerIsOpen() || !navOn || accountWithheld() || typeof spacesDrawer.showModal !== "function") {
      return;
    }
    closeFileMenu(false);
    drawerBrand();
    drawerFocusBack = true;
    spacesDrawer.showModal();
    renderDrawerPlan();
    navLoad(true);
    renderNav();
    // The conversation on screen, when it is listed; else the dialog's own first control (Close).
    var tree = drawerTreeEl();
    var on = tree && tree.querySelector(".nav-conv.is-current");
    if (on) on.focus();
  }

  // returnFocus: back to the menu button (a dismissal), or not (the customer went somewhere: focus is set there).
  function closeDrawer(returnFocus) {
    if (!drawerIsOpen()) return;
    drawerFocusBack = !!returnFocus;
    abandonTransition("drawer");
    spacesDrawer.close();
    if (returnFocus && shownElement(navMenuBtn)) navMenuBtn.focus();     // At once (the close event is later).
  }

  // ---- the account: hidden while it is confirmed, read again once it is the same account ----
  function navAfterCheck() {
    if (!navOn || accountWithheld()) return;
    syncSide();
    navLoad(false);
    renderNav();
  }

  function navEnable() {
    if (navOn || !spacesSide) return;
    navOn = true;
    document.documentElement.setAttribute("data-spaces-nav", "on");
    if (!navMenuBtn && navMenuTemplate && navMenuTemplate.content && navMenuTemplate.content.firstElementChild) {
      navMenuBtn = navMenuTemplate.content.firstElementChild.cloneNode(true);
      navMenuTemplate.parentNode.insertBefore(navMenuBtn, navMenuTemplate);
      navMenuBtn.addEventListener("click", openDrawer);
    }
    syncSide();
    navLoad(false);
    renderNav();
  }

  if (spacesSide && sideToggle) {
    sideToggle.addEventListener("click", function () { setSideOpen(!sideOpen); });
    if (sideNew) sideNew.addEventListener("click", function () { navNewSpace("side"); });
  }
  if (spacesDrawer) {
    if (drawerCloseBtn) drawerCloseBtn.addEventListener("click", function () { closeDrawer(true); });
    if (drawerNew) drawerNew.addEventListener("click", function () { navNewSpace("drawer"); });
    // Escape: closed, focus back to the menu button. Its cancel event comes at once, before any answer can arrive.
    spacesDrawer.addEventListener("cancel", function () {
      drawerFocusBack = true;
      abandonTransition("drawer");
    });
    // A click on the dimmed page beside the drawer closes it, like Close.
    spacesDrawer.addEventListener("click", function (event) {
      if (event.target === spacesDrawer) closeDrawer(true);
    });
    spacesDrawer.addEventListener("close", function () {
      if (spacesDrawer.open) return;      // Opened again meanwhile: this late event belongs to the earlier opening.
      abandonTransition("drawer");
      renderNav();
      var back = drawerFocusBack;
      drawerFocusBack = false;
      if (back && shownElement(navMenuBtn)) navMenuBtn.focus();
    });
  }
  if (NAV_WIDE) {
    var onWidthChange = function () {
      if (navWide()) closeDrawer(false);
      else abandonTransition("side");
      renderNav();
      navLoad(false);
    };
    if (typeof NAV_WIDE.addEventListener === "function") NAV_WIDE.addEventListener("change", onWidthChange);
    else if (typeof NAV_WIDE.addListener === "function") NAV_WIDE.addListener(onWidthChange);
  }

  if (SPACES_OFFERED && spacesTemplate && spacesTemplate.content && spacesTemplate.content.firstElementChild &&
      spacesDialog && spaceBar) {
    spacesNew.addEventListener("submit", createInSpaces);
    spacesBack.addEventListener("click", function () { showSpacesList(); });
    if (spacesSearchInput) {
      spacesSearchInput.maxLength = SPACE_NAME_MAX;
      spacesSearchInput.addEventListener("input", function () {
        if (spacesView && spacesView.kind === "spaces") renderSpaces(spacesView);
      });
      spacesSearchInput.addEventListener("keydown", onSpacesSearchKey);
    }
    spacesList.addEventListener("keydown", onSpacesListKey);
    spacesClose.addEventListener("click", dismissSpacesDialog);
    // Escape closes the dialog; its cancel event comes first and at once, so a pending transition is abandoned before
    // any answer can arrive (the close event that follows is asynchronous).
    spacesDialog.addEventListener("cancel", function () {
      if (creating && creating.origin === "dialog") abandonCreation(creating);
      abandonTransition("dialog");
    });
    spacesDialog.addEventListener("close", function () {
      // The close event arrives after the dialog closed; when it was opened again meanwhile, this late
      // event belongs to the earlier opening and must not end the new one.
      if (spacesDialog.open) return;
      abandonTransition("dialog");
      spacesView = null;
      creationNotice = null;           // Said until the dialog is dismissed.
      closeSpacesMenus();
      if (spaceAsk && spaceAsk.open) spaceAsk.close();
      // What the dialog changed, or created after it was dismissed, is read again by My Spaces (when on screen).
      navLoad(true);
      // Dismissed: focus returns to the control that opened the dialog (when still on screen). After a conversation
      // was entered there is none to return to: focus stays in the message box.
      var back = spacesReturnFocus;
      spacesReturnFocus = null;
      if (back && shownElement(back)) back.focus();
      else if (back && back.getAttribute && back.getAttribute("data-nav-key")) {
        var tree = sideTreeEl();
        var again = tree && tree.querySelector('[data-nav-key="' + back.getAttribute("data-nav-key") + '"]');
        if (again) again.focus();
        else if (spacesBtn && shownElement(spacesBtn)) spacesBtn.focus();
      } else if (back && spacesBtn && shownElement(spacesBtn)) spacesBtn.focus();
    });
    // The Space page's tabs (Left and Right move between them, as in any tab list) and its options menu.
    if (spacesTabConversations && spacesTabInstructions) {
      spacesTabConversations.addEventListener("click", function () {
        var view = spacesView;
        if (!view || view.kind !== "space") return;
        manageBar(view);
        if (view.conversations) renderConversations(view);
        else setSpacesStatus("");
      });
      spacesTabInstructions.addEventListener("click", function () {
        var view = spacesView;
        if (!view || view.kind !== "space") return;
        if (spacesTabInstructions.getAttribute("aria-selected") === "true" && spacesManage.firstChild) return;
        editSpace(view, "instructions");
      });
      spacesTabs.addEventListener("keydown", function (event) {
        if (event.key !== "ArrowLeft" && event.key !== "ArrowRight" && event.key !== "Home" && event.key !== "End") return;
        event.preventDefault();
        var to = document.activeElement === spacesTabConversations ? spacesTabInstructions : spacesTabConversations;
        if (event.key === "Home") to = spacesTabConversations;
        if (event.key === "End") to = spacesTabInstructions;
        to.focus();
        to.click();
      });
    }
    if (spaceMenuBtn && spaceMenu) {
      wireSpacesMenu(spaceMenuBtn, spaceMenu);
      document.getElementById("spaces-space-rename").addEventListener("click", function () {
        closeSpacesMenus();
        if (spacesView && spacesView.kind === "space") renameSpace(spacesView);
      });
      document.getElementById("spaces-space-delete").addEventListener("click", function () {
        closeSpacesMenus();
        if (spacesView && spacesView.kind === "space") confirmDeleteSpace(spacesView);
      });
    }
    spaceLeave.addEventListener("click", leaveSpace);
    if (spaceConversations) {
      spaceConversations.addEventListener("click", function () { if (SPACE) openSpacesDialog(SPACE.space); });
    }
    if (spaceBarSpace) {
      spaceBarSpace.addEventListener("click", function () { if (SPACE) openSpacesDialog(SPACE.space); });
    }
    if (spaceNew) spaceNew.addEventListener("click", newConversationInSpace);
    // Asked once the page has established whose content it shows (the account question, startAccountCheck, comes
    // first on every accounts deployment): may this account use Spaces? Anything but a list is "no". Its answer
    // also shows the account menu and the plan. Asked again only if its answer was dropped by an authentication
    // change before it arrived.
    askSpacesAccess = function () {
      spacesAskedIn = authGeneration;
      spacesRequest("GET", "/api/spaces?limit=1").then(function (r) {
        spacesAnswered = true;
        if (signedInAnswer(r)) {
          // The account menu and the plan already follow the account answer (Phase 4C.3); this shows the menu on a
          // deployment without the account question, and asks for nothing more.
          showAccountMenu();
          if (ACCOUNTS_OFFERED) accountSignedIn = true;
        } else if (ACCOUNTS_OFFERED && r.status === 401 && accountOwner === ACCOUNT_SIGNED_OUT) {
          showPlan("free");               // Not signed in (established by the account answer): the free chat.
        }
        if (r.status !== 200 || !r.data || !Array.isArray(r.data.spaces)) return;   // Nothing to reopen.
        if (!spacesBtn) {
          spacesBtn = spacesTemplate.content.firstElementChild.cloneNode(true);
          spacesTemplate.parentNode.insertBefore(spacesBtn, spacesTemplate);
          spacesBtn.addEventListener("click", function () { openSpacesDialog(); });
        }
        navEnable();                      // My Spaces: the side panel (wide screens) or the drawer's menu button.
        if (START.space) restoreFromAddress();
        else if (START.spaces && !inFlight && TURNS.length === 0) openSpacesDialog();
      }, function () { /* not offered */ });
    };
    whenAccountKnown(askSpacesAccess);   // Asked once the page knows whom it shows (startAccountCheck).
  }

  // ---- End & erase ---------------------------------------------------------------
  /* Ends the conversation on this device and asks the server to remove its
     temporary session memory. Confirmation is a native modal dialog with fixed
     copy (index.html). On confirmation: abort the browser request, clear every
     turn, the failed exchange, the rendered thread, the session id and the
     composer draft, then -- only when a session id existed -- send a separate
     request to /api/chat/session/end for it (and ask again for any earlier id
     whose removal is still unconfirmed). Cookies (the daily-allowance cookie or
     an account cookie) are never touched. The receipt below states what was
     and was not erased; it never shows server text. */
  var eraseBtn = document.getElementById("erase-btn");
  var eraseDialog = document.getElementById("erase-dialog");
  var eraseConfirm = document.getElementById("erase-dialog-confirm");
  var eraseCancel = document.getElementById("erase-dialog-cancel");
  var eraseReceipt = document.getElementById("erase-receipt");
  var eraseReceiptText = document.getElementById("erase-receipt-text");
  var eraseReceiptNote = document.getElementById("erase-receipt-note");
  var eraseRetry = document.getElementById("erase-retry");

  var RECEIPT_REMOVED = "Ended on this device. Kalillac removed this session’s temporary conversation memory. Any active response was asked to stop.";
  var RECEIPT_NOT_FOUND = "Ended on this device. Kalillac found no temporary session memory to remove.";
  var RECEIPT_LIMITS = "Information already sent to AI or search providers, required allowance records, and operational or security logs are not erased by this action. Provider processing may not stop immediately.";
  var RECEIPT_FAILED = "Cleared from this device, but Kalillac could not confirm removal of its temporary server memory.";
  var RECEIPT_LOCAL = "Cleared from this device. No Kalillac session had been confirmed for this conversation.";
  var ERASE_CONFIRM_FALLBACK = "End and erase this conversation? This clears it from this device, " +
                               "and asks Kalillac to remove its temporary memory of this session. " +
                               "This can’t be undone.";

  function hasErasable() {
    return inFlight || TURNS.length > 0 || !!failedExchange || !!SESSION_ID ||
           input.value !== "" || !!thread.querySelector(".msg");
  }

  // End & erase would empty the message box, so it needs the send authority too.
  function syncEraseEnabled() {
    if (eraseBtn) eraseBtn.disabled = !hasAuthority() || !hasErasable();
  }

  /* The notice leaves on its own about RECEIPT_SHOW_MS after it appears,
     counted in RECEIPT_TICK_MS steps that do not count while the pointer is
     over it or focus is inside it, so reading or reaching Dismiss never loses
     it. An unconfirmed removal (with Retry erase) stays until dismissed or
     retried. Dismiss closes it at any time. It leaves with a short fade, or at
     once under reduced motion, and takes no space afterwards. */
  var eraseReceiptDismiss = document.getElementById("erase-receipt-dismiss");
  var RECEIPT_SHOW_MS = 12000;
  var RECEIPT_TICK_MS = 250;
  var RECEIPT_FADE_MS = 160;
  var receiptLeft = 0;
  var receiptTicker = null;
  var receiptHeld = false;
  var receiptFadeTimer = null;

  function stopReceiptTicker() {
    if (receiptTicker !== null) {
      window.clearInterval(receiptTicker);
      receiptTicker = null;
    }
  }

  function receiptHolding() {
    return receiptHeld || eraseReceipt.contains(document.activeElement);
  }

  function hideEraseReceipt() {
    if (!eraseReceipt || eraseReceipt.hidden) return;
    stopReceiptTicker();
    var hadFocus = eraseReceipt.contains(document.activeElement);
    var reduce = window.matchMedia &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    function finish() {
      receiptFadeTimer = null;
      eraseReceipt.hidden = true;
      eraseReceipt.classList.remove("is-leaving");
      if (hadFocus) input.focus({ preventScroll: true });
    }

    if (reduce) {
      finish();
      return;
    }
    eraseReceipt.classList.add("is-leaving");
    receiptFadeTimer = window.setTimeout(finish, RECEIPT_FADE_MS);
  }

  function showEraseReceipt(text, withLimits, retry) {
    if (!eraseReceipt) return;
    stopReceiptTicker();
    if (receiptFadeTimer !== null) {
      window.clearTimeout(receiptFadeTimer);
      receiptFadeTimer = null;
    }
    eraseReceipt.classList.remove("is-leaving");
    eraseReceiptText.textContent = text;
    eraseReceiptNote.textContent = withLimits ? RECEIPT_LIMITS : "";
    eraseReceiptNote.hidden = !withLimits;
    eraseRetry.hidden = !retry;
    eraseRetry.disabled = false;
    eraseReceipt.classList.toggle("is-failed", !!retry);
    eraseReceipt.hidden = false;

    if (retry) return;                // stays until dismissed or retried
    receiptLeft = RECEIPT_SHOW_MS;
    receiptTicker = window.setInterval(function () {
      if (receiptHolding()) return;
      receiptLeft -= RECEIPT_TICK_MS;
      if (receiptLeft <= 0) hideEraseReceipt();
    }, RECEIPT_TICK_MS);
  }

  if (eraseReceipt) {
    eraseReceipt.addEventListener("mouseenter", function () { receiptHeld = true; });
    eraseReceipt.addEventListener("mouseleave", function () { receiptHeld = false; });
  }
  if (eraseReceiptDismiss) eraseReceiptDismiss.addEventListener("click", hideEraseReceipt);

  function eraseIdsIn(state) {
    return Object.keys(eraseAttempts).filter(function (id) {
      return eraseAttempts[id].state === state;
    });
  }

  /* A confirmed or local-only receipt makes way for the next conversation; an
     unconfirmed removal stays on screen with Retry erase until it succeeds. */
  function dismissSettledEraseReceipt() {
    if (eraseReceipt && !eraseReceipt.hidden && Object.keys(eraseAttempts).length === 0) {
      stopReceiptTicker();
      eraseReceipt.hidden = true;
    }
  }

  /* One separate POST per id with its own AbortController: never the chat
     request's controller or signal. keepalive lets it outlive a page close
     where the browser allows; it does not guarantee delivery. After
     ERASE_TIMEOUT_MS the request is aborted and counts as unconfirmed. The
     timer is cleared however the request settles. Resolves "removed",
     "not_found" or null (unconfirmed). */
  var ERASE_TIMEOUT_MS = 10000;

  function postEraseRequest(sessionId) {
    return new Promise(function (resolve) {
      var eraseAbort = new AbortController();
      var settled = false;
      var timer = setTimeout(function () {
        eraseAbort.abort();
        finish(null);
      }, ERASE_TIMEOUT_MS);

      function finish(state) {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(state);
      }

      fetch("/api/chat/session/end", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId }),
        keepalive: true,
        signal: eraseAbort.signal
      })
        .then(function (res) {
          return res.text().then(function (body) {
            var data = parseJson(body);
            if (!res.ok || !data || data.ended !== true) return null;
            var state = data.kalillac_session_state;
            return state === "removed" || state === "not_found" ? state : null;
          });
        })
        .then(finish, function () { finish(null); });
    });
  }

  /* The receipt reflects the whole erase round once nothing in it is pending:
     any unconfirmed id gets the failure receipt and Retry erase; otherwise
     "removed" if any id was removed, else "not found". A fully confirmed
     round is then forgotten. */
  function renderEraseRound() {
    if (eraseIdsIn("pending").length) return;

    if (eraseIdsIn("failed").length) {
      showEraseReceipt(RECEIPT_FAILED, false, true);
      return;
    }

    var removed = eraseIdsIn("removed").length > 0;
    eraseAttempts = {};
    showEraseReceipt(removed ? RECEIPT_REMOVED : RECEIPT_NOT_FOUND, true, false);
  }

  /* Starts a new attempt for each id. Only an id's latest attempt may record
     its result, so an older completion can never overwrite a newer one, and
     ids completing out of order each keep their own result. */
  function requestErase(ids) {
    if (eraseRetry) eraseRetry.disabled = true;

    ids.forEach(function (id) {
      var attempt = ++eraseAttemptSeq;
      eraseAttempts[id] = { attempt: attempt, state: "pending" };

      postEraseRequest(id).then(function (state) {
        var entry = eraseAttempts[id];
        if (!entry || entry.attempt !== attempt) return;   // superseded or forgotten
        entry.state = state || "failed";
        renderEraseRound();
      });
    });
  }

  function endAndErase() {
    if (!hasAuthority()) return;
    // The opaque id is the only thing kept, and only for the request below.
    var sessionId = SESSION_ID;
    var requestWasActive = inFlight;
    // A homepage message not yet decided belongs to this conversation: it is cancelled with it, for good.
    var handoffCancelled = cancelHandoff();

    conversationEpoch++;
    if (controller) {
      try { controller.abort(); } catch (e) { /* already settled */ }
    }
    controller = null;

    TURNS.length = 0;
    SESSION_ID = null;
    failedExchange = null;
    while (thread.firstChild) {
      thread.removeChild(thread.firstChild);
    }
    showEmptyState();

    input.value = "";
    draftRevision++;
    conversationModeFromAccount();     // A new temporary conversation; the erased one's request keeps its own mode.
    stickToBottom = true;
    setBusy(false);
    autoGrow();
    syncSendEnabled();
    input.focus({ preventScroll: true });
    if (handoffCancelled) showHandoffNotice(COPY_HANDOFF_CANCELLED);

    if (sessionId) {
      // Earlier unconfirmed ids are asked again; pending ones keep their
      // in-flight attempt.
      var ids = eraseIdsIn("failed");
      if (ids.indexOf(sessionId) === -1) ids.push(sessionId);
      requestErase(ids);
    } else if (Object.keys(eraseAttempts).length === 0) {
      // No server session was ever confirmed to this page: nothing to ask the
      // server to remove. An earlier erase still in progress or unconfirmed
      // keeps its own receipt.
      showEraseReceipt(RECEIPT_LOCAL, requestWasActive, false);
    }
  }

  function eraseDialogOpen() {
    return !!(eraseDialog && eraseDialog.open);
  }

  function closeEraseDialog() {
    if (eraseDialogOpen()) eraseDialog.close();
    if (eraseBtn && !eraseBtn.disabled) eraseBtn.focus({ preventScroll: true });
  }

  function openEraseDialog() {
    if (!hasAuthority() || !hasErasable()) return;

    if (eraseDialog && eraseCancel && typeof eraseDialog.showModal === "function") {
      try {
        // The opener holds focus, so closing the dialog returns focus to it.
        if (eraseBtn) eraseBtn.focus({ preventScroll: true });
        if (!eraseDialog.open) eraseDialog.showModal();
        eraseCancel.focus();   // the safe choice has focus first
        return;
      } catch (e) {
        // Fall through to the browser's own confirmation.
      }
    }

    if (window.confirm(ERASE_CONFIRM_FALLBACK)) endAndErase();
  }

  if (eraseBtn) eraseBtn.addEventListener("click", openEraseDialog);

  if (eraseDialog && eraseConfirm && eraseCancel) {
    // Only a confirmation made while the dialog is open erases, so a repeated
    // click or key press can erase -- and ask the server -- only once.
    eraseConfirm.addEventListener("click", function () {
      if (!eraseDialogOpen()) return;
      eraseDialog.close();
      endAndErase();
    });
    eraseCancel.addEventListener("click", closeEraseDialog);
    // Tab and Shift+Tab cycle between the dialog's two buttons.
    eraseDialog.addEventListener("keydown", function (event) {
      if (event.key !== "Tab") return;
      var target = event.shiftKey ? eraseCancel : eraseConfirm;
      var other = target === eraseCancel ? eraseConfirm : eraseCancel;
      if (document.activeElement === target || !eraseDialog.contains(document.activeElement)) {
        event.preventDefault();
        other.focus();
      }
    });
    eraseDialog.addEventListener("cancel", function (event) {
      event.preventDefault();
      closeEraseDialog();
    });
    // The panel fills the dialog box, so only a backdrop click targets the
    // dialog element itself.
    eraseDialog.addEventListener("click", function (event) {
      if (event.target === eraseDialog) closeEraseDialog();
    });
  }

  if (eraseRetry) {
    eraseRetry.addEventListener("click", function () {
      var failed = eraseIdsIn("failed");
      if (failed.length) requestErase(failed);
    });
  }

  syncEraseEnabled();

  // ---- composer behavior ---------------------------------------------------
  function autoGrow() {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 168) + "px";
  }

  input.addEventListener("input", function () {
    // Any user edit (typing, paste, cut) makes this a newer draft.
    draftRevision++;
    // A homepage message still being decided is then never sent by itself (finishHandoff keeps both texts).
    if (pendingHandoff !== null) pendingHandoff.automatic = false;
    autoGrow();
    syncSendEnabled();
  });

  input.addEventListener("keydown", function (e) {
    if (e.key !== "Enter" || e.shiftKey) return;
    // On touch keyboards Enter should insert a newline; the Send button sends.
    var coarse = window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
    if (coarse) return;
    e.preventDefault();
    if (!inFlight) send();
  });

  actionBtn.addEventListener("click", function (e) {
    e.preventDefault();
    if (inFlight) stop();
    else send();
  });

  form.addEventListener("submit", function (e) {
    e.preventDefault();
    if (!inFlight) send();
  });

  /* The composer box's own padding is part of the typing area: pressing on
     it -- not on the field, Send, or any other control -- focuses the message
     field without scrolling the page. The default is prevented only for those
     padding presses, so focus never leaves the field and no stray selection
     starts. The field and every control keep their native behavior; nothing
     is sent and the text is not changed. */
  var composerShell = document.getElementById("composer-shell");
  var COMPOSER_CONTROLS = 'button, a[href], input, textarea, select, label, ' +
                          '[contenteditable]:not([contenteditable="false"])';

  composerShell.addEventListener("mousedown", function (e) {
    if (e.button !== 0) return;
    var target = e.target;
    if (target && target.closest && target.closest(COMPOSER_CONTROLS)) return;
    e.preventDefault();
    input.focus({ preventScroll: true });
  });

  // Empty-state example prompts. Clicking one puts exactly its own text in
  // the composer; it never sends. The visitor can edit before sending.
  var hints = document.querySelectorAll(".hint");

  // Quietly guide the eye across the three starters while the composer is
  // untouched. Hover pauses the guide so only the hovered chip is highlighted.
  // Leaving the chips resumes from the same guide position. Typing or choosing
  // a starter dismisses the guide permanently for this page session.
  var hintGuideTimer = null;
  var hintGuideIndex = 0;
  var hintGuideDismissed = false;

  function clearHintGuide() {
    for (var i = 0; i < hints.length; i++) {
      hints[i].classList.remove("hint-guide-active");
    }
  }

  function clearHintGuideTimer() {
    if (hintGuideTimer !== null) {
      window.clearInterval(hintGuideTimer);
      hintGuideTimer = null;
    }
  }

  function stopHintGuide() {
    hintGuideDismissed = true;
    clearHintGuideTimer();
    clearHintGuide();
  }

  function pauseHintGuide() {
    if (hintGuideDismissed) return;
    clearHintGuideTimer();
    clearHintGuide();
  }

  function showHintGuide(index) {
    clearHintGuide();
    if (hints[index]) {
      hints[index].classList.add("hint-guide-active");
    }
  }

  function runHintGuide() {
    if (hintGuideDismissed || !hints.length) return;

    if (window.matchMedia &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      return;
    }

    showHintGuide(hintGuideIndex);

    clearHintGuideTimer();
    hintGuideTimer = window.setInterval(function () {
      hintGuideIndex = (hintGuideIndex + 1) % hints.length;
      showHintGuide(hintGuideIndex);
    }, 1400);
  }

  function startHintGuide() {
    hintGuideDismissed = false;
    hintGuideIndex = 0;
    runHintGuide();
  }

  function resumeHintGuideAfterHover() {
    // mouseleave fires before mouseenter while moving between chips. Wait one
    // event turn and resume only if the pointer is no longer over ANY chip.
    window.setTimeout(function () {
      if (hintGuideDismissed) return;

      for (var i = 0; i < hints.length; i++) {
        if (hints[i].matches(":hover")) return;
      }

      runHintGuide();
    }, 0);
  }

  for (var h = 0; h < hints.length; h++) {
    hints[h].addEventListener("mouseenter", pauseHintGuide);
    hints[h].addEventListener("mouseleave", resumeHintGuideAfterHover);

    hints[h].addEventListener("click", function () {
      if (!hasAuthority()) return;     // it would replace a message kept for copying
      if (accountWithheld()) return;   // the composer is locked while the account is confirmed
      stopHintGuide();

      input.value = this.getAttribute("data-prompt") || "";
      draftRevision++;   // the user chose new composer text
      autoGrow();
      syncSendEnabled();
      input.focus();
    });
  }

  input.addEventListener("input", function () {
    if (input.value.trim().length > 0) {
      stopHintGuide();
    }
  });

  startHintGuide();

  /* iOS: the software keyboard shrinks the visual viewport rather than the
     layout viewport, so track it and keep the newest message in view. */
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", function () {
      if (stickToBottom) scrollToBottom(true);
    });
  }

  /* ---- the homepage's one-time handoff -------------------------------------
     The homepage stores one envelope in this tab's sessionStorage when its
     Send is pressed: { v: 1, draft, nonce, createdAt } -- the trimmed draft, a
     random 32-hex-digit nonce and the creation time. It is read once, when
     this page loads, and removed BEFORE anything else is checked or sent --
     except a well-formed envelope HANDOFF_MAX_AGE_MS old or older, which this
     page can never take: that is left exactly where it is, so the homepage
     can still give the message back. A direct visit finds nothing and
     touches nothing. The key, shape and limits match site/src/App.tsx.

     Only a well-formed envelope whose nonce this tab has not taken before is
     used, and it is sent only when all of this holds:
     - it is less than HANDOFF_SEND_MS old. The homepage gives the draft back
       after 10 seconds without this page, and that is later than this
       deadline, so once the homepage has given a draft back this page can no
       longer send it -- whether or not the homepage could withdraw it, and
       without depending on the homepage's timer;
     - it was removed, and its nonce was recorded in the ledger and read back.
     A well-formed envelope that fails any of these (but is not stale, from the
     future or already taken) is placed in the message box, unsent, with a
     notice. Nothing else is shown or sent -- including the homepage's
     withdrawn marker, { v: 1, withdrawn: nonce }, which it leaves in place of
     an envelope it took back but could not remove.

     Taking a message makes it this page's for good, so it is taken only in a
     way the homepage can see: its nonce is recorded in the ledger (which the
     homepage reads first, on every showing), or its envelope is removed and
     confirmed gone. When neither is verified, this page does not own it:
     - removal certainly failed: the message is left to the homepage,
       untouched, and only a notice says so -- the homepage still sees an
       envelope nobody took, and gives it back;
     - removal could not be confirmed: the envelope may still be there, or
       may be gone. It is put back, so the homepage can still give the
       message back; and the draft is kept here too, but read-only and never
       sendable: the send authority (see hasAuthority) is withheld for the
       rest of this page's life, and a notice says ownership could not be
       confirmed.

     The ledger, { v: 1, entries: [{ n, x }] } under HANDOFF_LEDGER_KEY, holds
     the nonce of every envelope taken in the last HANDOFF_RETAIN_MS -- never a
     message. An entry is dropped only once its envelope could not be accepted
     even after a clock correction of HANDOFF_SKEW_MS; a full list of live
     entries is never trimmed. A ledger that cannot be read, is malformed or
     full, or cannot be written and read back sends nothing. */
  var HANDOFF_KEY = "kalillac.handoff";
  var takenEnvelope = null;      // The well-formed envelope parseEnvelope last accepted (memory only).
  var HANDOFF_LEDGER_KEY = "kalillac.handoff.ledger";
  var HANDOFF_SEND_MS = 8000;
  var HANDOFF_MAX_AGE_MS = 60000;
  var HANDOFF_SKEW_MS = 5000;
  var HANDOFF_RETAIN_MS = HANDOFF_MAX_AGE_MS + HANDOFF_SKEW_MS;
  var HANDOFF_LEDGER_MAX = 32;
  var HANDOFF_MAX_CHARS = 4000;
  var COPY_HANDOFF_LATE = "The chat took too long to open, so your message wasn’t sent. " +
    "It’s in the message box. Press Send to send it.";
  var COPY_HANDOFF_UNCHECKED = "The chat didn’t send your message automatically, because this " +
    "browser’s storage didn’t allow its check against sending a message twice. It’s in the " +
    "message box. Press Send to send it.";
  var COPY_HANDOFF_LEFT = "Your message wasn’t sent, and it is still on the homepage: this browser’s " +
    "storage didn’t let the chat take it. Go back to the homepage to send it from there.";
  // These two are true whatever became of the message before: unsent, sending, answered or failed.
  var COPY_HANDOFF_UNVERIFIED = "Kalillac couldn’t verify this message’s status. To prevent it from " +
    "being sent twice, it remains read-only. You can select and copy it.";
  var COPY_HANDOFF_LEFT_UNVERIFIED = "Kalillac couldn’t verify this message’s status, so this chat " +
    "didn’t take it. If the homepage still has it, you can send it from there.";
  var handoffNotice = document.getElementById("handoff-notice");
  var handoffNoticeText = document.getElementById("handoff-notice-text");

  function isNonce(value) {
    return typeof value === "string" && /^[0-9a-f]{32}$/.test(value);
  }

  // The ledger's entries, or null when it cannot be read or is not exactly the expected shape.
  function readLedger(store) {
    var raw, ledger;
    try { raw = store.getItem(HANDOFF_LEDGER_KEY); } catch (e) { return null; }
    if (raw === null) return [];
    try { ledger = JSON.parse(raw); } catch (e) { return null; }
    if (!ledger || typeof ledger !== "object" || Array.isArray(ledger) ||
        Object.keys(ledger).sort().join() !== "entries,v" || ledger.v !== 1 ||
        !Array.isArray(ledger.entries) || ledger.entries.length > HANDOFF_LEDGER_MAX) return null;
    var seen = {};
    for (var i = 0; i < ledger.entries.length; i++) {
      var entry = ledger.entries[i];
      if (!entry || typeof entry !== "object" || Array.isArray(entry) ||
          Object.keys(entry).sort().join() !== "n,x" || !isNonce(entry.n) ||
          !Number.isSafeInteger(entry.x) || entry.x <= 0 || seen[entry.n]) return null;
      seen[entry.n] = true;
    }
    return ledger.entries;
  }

  // Records a nonce and reads it back; false when the list is full of live entries or storage fails.
  function recordNonce(store, entries, nonce, expires, now) {
    var kept = entries.filter(function (entry) { return entry.x > now; });
    if (kept.length >= HANDOFF_LEDGER_MAX) return false;
    kept.push({ n: nonce, x: expires });
    var serialized = JSON.stringify({ v: 1, entries: kept });
    try {
      store.setItem(HANDOFF_LEDGER_KEY, serialized);
      return store.getItem(HANDOFF_LEDGER_KEY) === serialized;
    } catch (e) {
      return false;
    }
  }

  /* A well-formed envelope -- exactly its four fields, this version, a nonce,
     a whole-millisecond time and a non-empty draft within the limit -- or null. */
  function parseEnvelope(raw) {
    var envelope;
    try { envelope = JSON.parse(raw); } catch (e) { return null; }
    if (!envelope || typeof envelope !== "object" || Array.isArray(envelope)) return null;
    if (Object.keys(envelope).sort().join() !== "createdAt,draft,nonce,v") return null;
    if (envelope.v !== 1 || typeof envelope.draft !== "string" || !isNonce(envelope.nonce) ||
        !Number.isSafeInteger(envelope.createdAt)) return null;
    if (!envelope.draft.trim() || Array.from(envelope.draft).length > HANDOFF_MAX_CHARS) return null;
    takenEnvelope = envelope;      // Its nonce and time, for the account check below (handoffCheckpoint).
    return envelope;
  }

  /* A message this page could not show it took, and whose removal it could
     not confirm: the envelope is put back exactly as it was -- harmless if it
     was never removed -- so the homepage can still give the message back once
     this page is gone; and this page keeps a read-only copy it never sends.
     It may still be the homepage's. */
  function unverifiedHandoff(store, raw, envelope) {
    try { store.setItem(HANDOFF_KEY, raw); } catch (e) { /* then this page's copy is the only one */ }
    return { draft: envelope.draft, notice: COPY_HANDOFF_UNVERIFIED, authority: "withheld" };
  }

  /* { draft, notice[, authority] }: notice is null only when the draft may be
     sent now; draft is null when the message was left to the homepage; and
     authority is "withheld" when this page could not show it took it. */
  function takeHandoff() {
    var store, raw;
    try {
      store = window.sessionStorage;
      raw = store.getItem(HANDOFF_KEY);
    } catch (e) {
      return null;
    }
    if (raw === null) return null;
    var envelope = parseEnvelope(raw);
    var now = Date.now();
    // Too old for this page ever to take, so not this page's to remove: it is left exactly
    // where it is, and the homepage can still give the message back.
    if (envelope !== null && now - envelope.createdAt >= HANDOFF_MAX_AGE_MS) return null;
    var removal = "kept";   // "removed", "kept" (certainly still there) or "unchecked"
    try {
      store.removeItem(HANDOFF_KEY);
      try {
        removal = store.getItem(HANDOFF_KEY) === null ? "removed" : "kept";
      } catch (e) {
        removal = "unchecked";
      }
    } catch (e) {
      removal = "kept";
    }

    if (envelope === null) return null;
    var age = now - envelope.createdAt;
    if (age < -HANDOFF_SKEW_MS || age >= HANDOFF_MAX_AGE_MS) return null;

    var left = { draft: null, notice: COPY_HANDOFF_LEFT };
    var entries = readLedger(store);
    if (entries === null) {
      if (removal === "unchecked") return unverifiedHandoff(store, raw, envelope);
      // Without the ledger, an earlier send of this very envelope cannot be ruled out: say nothing of its past.
      if (removal === "kept") return { draft: null, notice: COPY_HANDOFF_LEFT_UNVERIFIED };
      return { draft: envelope.draft, notice: COPY_HANDOFF_UNCHECKED };
    }
    for (var i = 0; i < entries.length; i++) {
      if (entries[i].n === envelope.nonce) return null;   // taken before: never sent or shown again
    }
    var recorded = recordNonce(store, entries, envelope.nonce, envelope.createdAt + HANDOFF_RETAIN_MS, now);
    if (!recorded && removal === "kept") return left;     // nothing would show the homepage it was taken
    if (!recorded && removal === "unchecked") return unverifiedHandoff(store, raw, envelope);
    if (age >= HANDOFF_SEND_MS) return { draft: envelope.draft, notice: COPY_HANDOFF_LATE };
    if (removal !== "removed" || !recorded) return { draft: envelope.draft, notice: COPY_HANDOFF_UNCHECKED };
    return { draft: envelope.draft, notice: null };
  }

  function hideHandoffNotice() {
    if (handoffNotice) handoffNotice.hidden = true;
  }

  /* For the rest of this page's life: the message box is read-only, and
     Send, End & erase and the example prompts are disabled -- the visible
     side of the refusals in requestReply() and every way into it. */
  function withholdAuthority() {
    form.setAttribute("data-authority", "withheld");
    input.readOnly = true;
    for (var i = 0; i < hints.length; i++) hints[i].disabled = true;
    syncSendEnabled();
  }

  /* Which account the homepage showed when its Send was pressed (Phase 4C.2 initial authentication and handoff
     failure corrections), so that on an accounts deployment a message it hands over is used only for that same
     account, and sent by itself only while that is still certain. Without accounts nothing here applies: the message
     is taken exactly as before.

     The record. Beside the envelope (unchanged) the homepage writes, under HANDOFF_FROM_KEY, { v: 1, nonce, from }:
     the envelope's nonce, and from = "anonymous" (the server said no one is signed in), "unknown" (the homepage had
     no answer yet), or a tag "<salt>.<hex SHA-256 of salt + ':' + address>" made with a fresh random salt for that
     one Send (site/src/customer-session.ts). The tag is account-associated, pseudonymous information: it holds no
     address or id, but anyone who can read it can test a guessed address against it. It is a consistency check for
     this page only, never authentication: the server alone decides what any request may do. Its lifetime is the
     envelope's: bound to it by the nonce (a record for another envelope is ignored), removed by this page at once,
     and by the homepage when it withdraws or replaces its envelope.

     The origin, classified once, as the envelope is taken (takeHandoffAccount):
       anonymous / tag    verifiable (cleanup may still have failed: the record could not be removed);
       declared-unknown   the homepage did not know its account;
       absent             no record (an older homepage, or one that could not write it);
       unreadable         storage could not be read;
       malformed          not a well-formed record;
       inconsistent       a record for another envelope.
     Only "anonymous" and "tag" can ever be verified.

     The decision. A pending message (memory only, never stored) is decided at a checkpoint: whenever this page has
     just established or re-confirmed its account (handoffCheckpoint). A decision is bound to the context it started
     in: the authentication generation, the latest account question and the account. It is current only while all
     three are unchanged and nothing is withheld, covered or being replaced. Every asynchronous step is followed by
     that check, and by the age check, immediately before anything is shown or sent.
       1. expired (the envelope's own 60 s limit)                -> discarded, nothing shown;
       2. origin not verifiable, or the comparison failed       -> discarded, nothing shown (never assumed to be
                                                                   this account's, and never offered for Send);
       3. verified as another account (or anonymous on one side) -> discarded, nothing shown;
       4. verified as this account:
            automatic still allowed, within the 8 s send window,
            and the record was cleaned up                       -> sent once, as before;
            otherwise                                           -> placed in the message box, unsent, for the
                                                                   customer's own Send.
       A decision overtaken while comparing (a notice, a return to view, a failed check and Try again, another
       answer) authorizes nothing. The next confirmation decides afresh against the then-current answer.
     Automatic sending, once withdrawn, never comes back: it is withdrawn by a failed first answer, by any
     overtaken decision, by the send window passing, and by a record that could not be removed. Whatever the
     outcome, the message is decided once (consumed), and the nonce ledger still prevents it from being taken twice. */
  var HANDOFF_FROM_KEY = "kalillac.handoff.from";
  var HANDOFF_TAG = /^([0-9a-f]{32})\.([0-9a-f]{64})$/;
  var COPY_HANDOFF_OTHER_ACCOUNT = "The account signed in here isn’t the one you were using on the homepage, so " +
    "your message wasn’t sent or kept. If it’s meant for this account, write it here.";
  var COPY_HANDOFF_UNVERIFIED_ORIGIN = "Kalillac couldn’t confirm that your message from the homepage was written " +
    "in the account signed in here, so it wasn’t sent or kept. If it’s meant for this account, write it here.";
  var COPY_HANDOFF_EXPIRED = "Your message from the homepage waited too long for the account to be confirmed, so " +
    "it wasn’t sent or kept. If you still want to send it, write it here.";
  var COPY_HANDOFF_ACCOUNT_LATE = "Your message wasn’t sent automatically, because Kalillac couldn’t confirm in " +
    "time which account is signed in. It’s in the message box. Press Send to send it.";
  var COPY_HANDOFF_CANCELLED = "Your message from the homepage was cancelled with this conversation. It wasn\u2019t " +
    "sent and won\u2019t be.";
  var COPY_HANDOFF_COMBINED = "Your message from the homepage was added above what you typed here. Nothing has been " +
    "sent. Press Send when you\u2019re ready.";
  var pendingHandoff = null;     // { handoff, origin, createdAt, automatic, decision }: memory only, decided once.
  var handoffDecisions = 0;

  // The homepage's record for the envelope with this nonce, read and removed: { status, from, cleanupFailed }.
  function takeHandoffAccount(nonce) {
    var store, raw;
    try {
      store = window.sessionStorage;
      raw = store.getItem(HANDOFF_FROM_KEY);
    } catch (e) {
      return { status: "unreadable", from: null, cleanupFailed: true };
    }
    if (raw === null) return { status: "absent", from: null, cleanupFailed: false };
    var cleanupFailed;
    try {
      store.removeItem(HANDOFF_FROM_KEY);
      cleanupFailed = store.getItem(HANDOFF_FROM_KEY) !== null;
    } catch (e) {
      cleanupFailed = true;
    }
    var found = null;
    try { found = JSON.parse(raw); } catch (e) { found = null; }
    if (!found || typeof found !== "object" || Array.isArray(found) ||
        Object.keys(found).sort().join() !== "from,nonce,v" || found.v !== 1 || !isNonce(found.nonce) ||
        typeof found.from !== "string") {
      return { status: "malformed", from: null, cleanupFailed: cleanupFailed };
    }
    if (!isNonce(nonce) || found.nonce !== nonce) {
      return { status: "inconsistent", from: null, cleanupFailed: cleanupFailed };
    }
    if (found.from === "anonymous") return { status: "anonymous", from: "anonymous", cleanupFailed: cleanupFailed };
    if (HANDOFF_TAG.test(found.from)) return { status: "tag", from: found.from, cleanupFailed: cleanupFailed };
    if (found.from === "unknown") return { status: "declared-unknown", from: null, cleanupFailed: cleanupFailed };
    return { status: "malformed", from: null, cleanupFailed: cleanupFailed };
  }

  // A verifiable origin against the account this page has established: "same", "other" or "failed".
  function handoffAccountMatch(origin) {
    if (origin.status === "anonymous") return Promise.resolve(accountOwner === ACCOUNT_SIGNED_OUT ? "same" : "other");
    if (accountOwner === ACCOUNT_SIGNED_OUT) return Promise.resolve("other");
    var tag = HANDOFF_TAG.exec(origin.from);
    var subtle = window.crypto && window.crypto.subtle;
    if (!tag || !subtle || typeof TextEncoder !== "function" || typeof establishedEmail !== "string") {
      return Promise.resolve("failed");
    }
    var digest;
    try {
      digest = subtle.digest("SHA-256", new TextEncoder().encode(tag[1] + ":" + establishedEmail));
    } catch (e) {
      return Promise.resolve("failed");
    }
    return Promise.resolve(digest).then(function (buffer) {
      var bytes = new Uint8Array(buffer), hex = "";
      for (var i = 0; i < bytes.length; i++) hex += (bytes[i] < 16 ? "0" : "") + bytes[i].toString(16);
      return hex === tag[2] ? "same" : "other";
    }, function () { return "failed"; });
  }

  // Past the envelope's own limit (or a time this page cannot trust): never shown or sent.
  function handoffExpired(waiting) {
    var age = Date.now() - waiting.createdAt;
    return !(waiting.createdAt > 0) || age >= HANDOFF_MAX_AGE_MS || age < -HANDOFF_SKEW_MS;
  }

  // Whether a decision may still act: its message is the pending one and nothing has changed since it started.
  function handoffCurrent(decision) {
    return pendingHandoff !== null && pendingHandoff.decision === decision && decision.auth === authGeneration &&
      decision.question === accountAsked && decision.owner === accountOwner && !accountReplacing &&
      !accountWithheld();
  }

  // Called whenever this page has established or re-confirmed its account. Starts (or restarts) the decision.
  function handoffCheckpoint() {
    var waiting = pendingHandoff;
    if (waiting === null || accountReplacing || accountWithheld()) return;
    if (waiting.decision !== null) {
      if (handoffCurrent(waiting.decision)) return;   // Already deciding, in this very context.
      waiting.automatic = false;                       // Overtaken: never sent by itself any more.
    }
    var decision = { id: ++handoffDecisions, auth: authGeneration, question: accountAsked, owner: accountOwner };
    waiting.decision = decision;
    if (handoffExpired(waiting)) {
      finishHandoff(waiting, "expired");
      return;
    }
    if (waiting.origin.status !== "anonymous" && waiting.origin.status !== "tag") {
      finishHandoff(waiting, "failed");
      return;
    }
    handoffAccountMatch(waiting.origin).then(function (match) {
      if (!handoffCurrent(decision)) {
        // Overtaken while comparing: this result authorizes nothing. The next confirmation decides afresh.
        if (pendingHandoff === waiting) waiting.automatic = false;
        return;
      }
      finishHandoff(waiting, match);
    });
  }

  /* Confirmed End & erase (Phase 4C.2 submission lifecycle): the pending message is consumed without being used. An
     outstanding comparison then finds it gone (handoffCurrent, finishHandoff), no later checkpoint has anything to
     decide, and the envelope is already taken and ledgered, so a reload or a replayed envelope cannot bring it back. */
  function cancelHandoff() {
    if (pendingHandoff === null) return false;
    pendingHandoff = null;
    return true;
  }

  function showHandoffNotice(text) {
    if (!handoffNotice || !handoffNoticeText) return;
    handoffNotice.hidden = false;
    handoffNoticeText.textContent = text;
  }

  // The one place a pending message is used: consumed first, then discarded, placed unsent, or sent once.
  function finishHandoff(waiting, outcome) {
    if (pendingHandoff !== waiting) return;
    pendingHandoff = null;
    if (outcome === "same" && handoffExpired(waiting)) outcome = "expired";
    if (outcome === "other") return applyHandoff({ draft: null, notice: COPY_HANDOFF_OTHER_ACCOUNT });
    if (outcome === "expired") return applyHandoff({ draft: null, notice: COPY_HANDOFF_EXPIRED });
    if (outcome !== "same") return applyHandoff({ draft: null, notice: COPY_HANDOFF_UNVERIFIED_ORIGIN });
    var handoff = { draft: waiting.handoff.draft, notice: waiting.handoff.notice, authority: waiting.handoff.authority };
    if (handoff.notice === null) {
      if (waiting.origin.cleanupFailed) handoff.notice = COPY_HANDOFF_UNCHECKED;
      else if (!waiting.automatic || Date.now() - waiting.createdAt >= HANDOFF_SEND_MS) {
        handoff.notice = COPY_HANDOFF_ACCOUNT_LATE;
      }
    }
    // Text typed here while it was being decided is never replaced: the homepage message goes above it, unsent.
    if (handoff.draft !== null && handoff.authority !== "withheld" && input.value.trim() !== "") {
      handoff.draft = handoff.draft + "\n\n" + input.value;
      if (handoff.notice === null || handoff.notice === COPY_HANDOFF_ACCOUNT_LATE) handoff.notice = COPY_HANDOFF_COMBINED;
    }
    applyHandoff(handoff);
  }

  function applyHandoff(handoff) {
    if (handoff.draft !== null) {
      // The homepage's draft becomes this conversation's first message, once.
      // It is shown only as text (addUserMessage) and goes through the same
      // send() as any typed message -- or, when it may not be sent now, waits
      // in the message box with a notice -- read-only, when this page could
      // not show it took it.
      stopHintGuide();
      if (handoff.authority === "withheld") withholdAuthority();
      input.value = handoff.draft;
      draftRevision++;
      autoGrow();
      syncSendEnabled();
    }
    if (handoff.notice === null) {
      send();
    } else if (handoffNotice && handoffNoticeText) {
      handoffNotice.hidden = false;
      handoffNoticeText.textContent = handoff.notice;
    }
  }

  if (emptyState) conversation.classList.add("is-empty");
  placeStarter();
  syncSendEnabled();

  var handoff = takeHandoff();
  // Accounts deployments only: the homepage's account record is read and removed (a stray one too). Without accounts
  // nothing more is read from storage than before.
  var handoffOrigin = ACCOUNTS_OFFERED ? takeHandoffAccount(takenEnvelope !== null ? takenEnvelope.nonce : null) : null;
  if (handoff !== null && handoff.draft !== null && ACCOUNTS_OFFERED) {
    // An accounts deployment: held in this page's memory, unseen, until it is decided (handoffCheckpoint).
    stopHintGuide();
    if (handoff.authority === "withheld") withholdAuthority();
    pendingHandoff = { handoff: handoff, origin: handoffOrigin, automatic: true, decision: null,
                       createdAt: takenEnvelope !== null ? takenEnvelope.createdAt : 0 };
  } else if (handoff !== null) {
    applyHandoff(handoff);
  }
  // Accounts deployments: the page's first question, whom it shows; everything account-associated waits for it.
  if (ACCOUNTS_OFFERED) startAccountCheck();
  input.focus();
})();
