"use strict";

// CEO 工具轨道的 keyed 视图：按稳定身份复用组/轮次/工具节点，普通帧只 patch 数据字段。

function ceoToolRailCallKey(value = "") {
    const raw = String(value || "").trim();
    if (!raw) return "";
    const separator = raw.indexOf("|");
    return separator >= 0 ? raw.slice(0, separator) : raw;
}

function ceoToolRailElementFromHtml(html = "") {
    const template = document.createElement("template");
    template.innerHTML = String(html || "").trim();
    return template.content?.firstElementChild || null;
}

// 整段重写会换掉用户选中的那个文本节点，选区随即塌成元素上的光标；按元素内字符偏移原位放回。
function ceoToolRailRewriteHtml(element, html) {
    const captured = typeof captureElementSelectionOffsets === "function"
        ? captureElementSelectionOffsets(element)
        : null;
    element.innerHTML = html;
    if (captured && typeof restoreElementSelectionOffsets === "function") {
        restoreElementSelectionOffsets(element, captured);
    }
}

// 面板整段重写会换掉「读取记忆」里用户点开的 note 行：重写前按身份记账，重写后原位放回。
function ceoToolRailRewritePanel(panel, html) {
    const openKeys = typeof captureNoteReadOpenKeys === "function" ? captureNoteReadOpenKeys(panel) : [];
    ceoToolRailRewriteHtml(panel, html);
    panel.__ceoRenderedHtml = String(html || "");
    if (openKeys.length && typeof applyNoteReadOpenKeys === "function") applyNoteReadOpenKeys(panel, openKeys);
}

function ceoToolRailDirectChildren(parent, className) {
    return Array.from(parent?.children || []).filter((child) => child?.classList?.contains?.(className));
}

function ceoToolRailDirectChild(parent, className) {
    return ceoToolRailDirectChildren(parent, className)[0] || null;
}

function ceoToolRailRoundChildren(parent) {
    const rounds = [];
    Array.from(parent?.children || []).forEach((child) => {
        if (child?.classList?.contains?.("task-trace-round-group")) {
            rounds.push(child);
            return;
        }
        if (!child?.classList?.contains?.("task-trace-live-steps") && child?.dataset?.ceoRailRoundHost !== "true") return;
        rounds.push(...ceoToolRailDirectChildren(child, "task-trace-round-group"));
    });
    return rounds;
}

function ceoToolRailRoundParent(group) {
    if (group?.classList?.contains?.("task-trace-step--bare")) return group;
    return ceoToolRailDirectChild(group, "task-trace-body");
}

function ceoToolRailSetDataClasses(element, classes) {
    const previous = Array.isArray(element?.__ceoDataClasses) ? element.__ceoDataClasses : [];
    previous.forEach((name) => element.classList.remove(name));
    classes.forEach((name) => element.classList.add(name));
    element.__ceoDataClasses = [...classes];
}

function ceoToolRailGroupClasses(step, extraClass = "") {
    if (step?.bare) return ["task-trace-step", "task-trace-step--bare"];
    const classes = ["interaction-step", "task-trace-step", String(step?.status || "info")];
    const normalizedExtraClass = String(extraClass || "").trim();
    if (normalizedExtraClass) classes.push(normalizedExtraClass);
    if (String(step?.turnText || "").trim()) classes.push("task-trace-step--turn-text");
    return classes;
}

function ceoToolRailToolIdentity(tool, roundKey, occurrence = 0) {
    const callKey = ceoToolRailCallKey(tool?.tool_call_id);
    if (callKey) return `call:${callKey}`;
    return `fallback:${roundKey}:${String(tool?.tool_name || "").trim()}:${occurrence}`;
}

function ceoToolRailBuildModel(descriptors = [], { interruptedMarker = false } = {}) {
    const groups = [];
    const groupKeys = new Set();
    const toolIdentities = new Set();
    let lastGroupIndex = -1;
    descriptors.forEach((step, index) => {
        if (!step?.textOnly) lastGroupIndex = index;
    });
    for (let index = 0; index < descriptors.length; index += 1) {
        const step = descriptors[index];
        const key = String(step?.traceKey || "").trim();
        if (!key || groupKeys.has(key)) return null;
        groupKeys.add(key);
        const rounds = [];
        const roundKeys = new Set();
        for (const round of (Array.isArray(step?.rounds) ? step.rounds : [])) {
            const roundKey = typeof traceTurnRoundKey === "function" ? traceTurnRoundKey(round) : "";
            if (!roundKey || roundKeys.has(roundKey)) return null;
            roundKeys.add(roundKey);
            const renderRound = { round_id: roundKey, created_at: String(round?.created_at || "") };
            const tools = [];
            const roundTools = Array.isArray(round?.tools) ? round.tools : [];
            const fallbackOccurrences = new Map();
            for (let toolIndex = 0; toolIndex < roundTools.length; toolIndex += 1) {
                const tool = roundTools[toolIndex];
                const toolKey = buildExecutionRoundToolKey(renderRound, tool, toolIndex);
                const toolName = String(tool?.tool_name || "").trim();
                const occurrence = fallbackOccurrences.get(toolName) || 0;
                fallbackOccurrences.set(toolName, occurrence + 1);
                const identity = ceoToolRailToolIdentity(tool, roundKey, occurrence);
                if (!toolKey || toolIdentities.has(identity)) return null;
                toolIdentities.add(identity);
                tools.push({ tool, toolIndex, toolKey, identity });
            }
            rounds.push({ round, roundKey, renderRound, tools });
        }
        groups.push({
            step,
            key,
            rounds,
            open: index === lastGroupIndex
                && !String(descriptors[lastGroupIndex]?.turnText || "").trim(),
            extraClass: interruptedMarker && index === descriptors.length - 1 ? "ceo-turn-interrupted" : "",
        });
    }
    return groups;
}

function ceoToolRailButtonSignature(row) {
    return JSON.stringify(Array.from(row?.querySelectorAll?.("button") || []).map((button) => ({
        type: String(button.getAttribute?.("type") || ""),
        ariaLabel: String(button.getAttribute?.("aria-label") || ""),
        title: String(button.getAttribute?.("title") || ""),
        fullViewRef: String(button.dataset?.fullViewRef || ""),
        traceMore: Object.prototype.hasOwnProperty.call(button.dataset || {}, "traceMore"),
        hidden: !!button.hidden,
    })));
}

const CEO_TOOL_RAIL_HYDRATION_KEYS = [
    "outputHydrated",
    "outputHydrating",
    "outputEndLine",
    "outputWindowSpan",
    "previewText",
];

function ceoToolRailPatchCode(existing, fresh) {
    if (!(existing instanceof HTMLElement) || !(fresh instanceof HTMLElement)) return false;
    const identityKeys = ["argumentsLookup", "outputRef", "tracePath", "tracePathHref"];
    const identityChanged = identityKeys.some((key) => String(existing.dataset?.[key] || "") !== String(fresh.dataset?.[key] || ""));
    Object.keys(existing.dataset || {}).forEach((key) => {
        if (CEO_TOOL_RAIL_HYDRATION_KEYS.includes(key)) return;
        if (!Object.prototype.hasOwnProperty.call(fresh.dataset || {}, key)) delete existing.dataset[key];
    });
    Object.entries(fresh.dataset || {}).forEach(([key, value]) => {
        if (CEO_TOOL_RAIL_HYDRATION_KEYS.includes(key)) return;
        existing.dataset[key] = value;
    });
    if (identityChanged) {
        CEO_TOOL_RAIL_HYDRATION_KEYS.forEach((key) => delete existing.dataset[key]);
        existing.__ceoHydrationGeneration = Number(existing.__ceoHydrationGeneration || 0) + 1;
    }
    const preserveAdoptedText = existing.__ceoPreserveAdoptedText === true;
    const preserveHydration = !identityChanged
        && (Boolean(existing.dataset.outputHydrated) || existing.dataset.outputHydrating === "true");
    let changed = identityChanged;
    if (!preserveAdoptedText && !preserveHydration && String(existing.textContent || "") !== String(fresh.textContent || "")) {
        ceoToolRailRewriteHtml(existing, fresh.innerHTML);
        changed = true;
    }
    delete existing.__ceoPreserveAdoptedText;
    if (changed && String(existing.dataset.tracePath || "").trim() && typeof decorateTraceCodePathButton === "function") {
        decorateTraceCodePathButton(existing);
    }
    return changed;
}

function ceoToolRailPatchField(existing, fresh) {
    if (!(existing instanceof HTMLElement) || !(fresh instanceof HTMLElement)) return false;
    const existingRow = existing.querySelector(".task-trace-label-row");
    const freshRow = fresh.querySelector(".task-trace-label-row");
    const existingCode = existing.querySelector(".task-trace-code");
    const freshCode = fresh.querySelector(".task-trace-code");
    if (!(existingRow instanceof HTMLElement) || !(freshRow instanceof HTMLElement)
        || !(existingCode instanceof HTMLElement) || !(freshCode instanceof HTMLElement)) return null;
    let changed = false;
    let iconsChanged = false;
    if (String(existing.className || "") !== String(fresh.className || "")) {
        existing.className = String(fresh.className || "");
        changed = true;
    }
    const existingLabel = existingRow.querySelector(".task-trace-label");
    const freshLabel = freshRow.querySelector(".task-trace-label");
    if (existingLabel && freshLabel && String(existingLabel.textContent || "") !== String(freshLabel.textContent || "")) {
        existingLabel.textContent = String(freshLabel.textContent || "");
        changed = true;
    }
    if (ceoToolRailButtonSignature(existingRow) !== ceoToolRailButtonSignature(freshRow)) {
        existingRow.innerHTML = freshRow.innerHTML;
        changed = true;
        iconsChanged = true;
    }
    if (String(existingCode.className || "") !== String(freshCode.className || "")) {
        existingCode.className = String(freshCode.className || "");
        changed = true;
    }
    if (ceoToolRailPatchCode(existingCode, freshCode)) changed = true;
    return { changed, iconsChanged };
}

function ceoToolRailPatchPanel(panel, tool, renderRound, toolKey, toolIndex) {
    const fresh = ceoToolRailElementFromHtml(renderExecutionRoundToolPanel(renderRound, tool, toolIndex));
    if (!(panel instanceof HTMLElement) || !(fresh instanceof HTMLElement)) return null;
    let changed = false;
    let iconsChanged = false;
    let hydrate = false;
    const dataClasses = Array.from(fresh.classList).filter((name) => name !== "is-active");
    if (JSON.stringify(panel.__ceoDataClasses || []) !== JSON.stringify(dataClasses)) {
        ceoToolRailSetDataClasses(panel, dataClasses);
        changed = true;
    }
    if (String(panel.dataset.toolKey || "") !== toolKey) {
        panel.dataset.toolKey = toolKey;
        changed = true;
    }
    const renderedHtml = String(fresh.innerHTML || "");
    // 内容没变就不碰 DOM：note 面板走不到字段级 patch（note 行没有 .task-trace-label-row），
    // 每次工具帧刷新都会整段重写一遍，用户点开的 note 正文因此被折回去。
    if (String(panel.__ceoRenderedHtml || "") === renderedHtml) {
        return { changed, iconsChanged, hydrate };
    }
    const existingFields = Array.from(panel.querySelectorAll(".task-trace-field"));
    const freshFields = Array.from(fresh.querySelectorAll(".task-trace-field"));
    if (existingFields.length !== freshFields.length) {
        ceoToolRailRewritePanel(panel, renderedHtml);
        return { changed: true, iconsChanged: true, hydrate: true };
    }
    if (!existingFields.length) {
        ceoToolRailRewritePanel(panel, renderedHtml);
        return { changed: true, iconsChanged: true, hydrate: true };
    }
    for (let index = 0; index < existingFields.length; index += 1) {
        const result = ceoToolRailPatchField(existingFields[index], freshFields[index]);
        if (!result) {
            ceoToolRailRewritePanel(panel, renderedHtml);
            return { changed: true, iconsChanged: true, hydrate: true };
        }
        changed = changed || result.changed;
        iconsChanged = iconsChanged || result.iconsChanged;
    }
    panel.__ceoRenderedHtml = renderedHtml;
    return { changed, iconsChanged, hydrate };
}

function ceoToolRailPatchChip(chip, tool, toolKey) {
    const model = buildRoundToolChipModel(tool, { toolKey });
    let changed = false;
    let iconsChanged = false;
    if (JSON.stringify(chip.__ceoDataClasses || []) !== JSON.stringify(model.classes)) {
        ceoToolRailSetDataClasses(chip, model.classes);
        changed = true;
    }
    const nextCallId = String(model.toolCallId || "");
    if (String(chip.dataset.toolCallId || "") !== nextCallId) {
        chip.dataset.toolCallId = nextCallId;
        changed = true;
    }
    const nextToolName = String(tool?.tool_name || "");
    if (String(chip.dataset.toolName || "") !== nextToolName) {
        chip.dataset.toolName = nextToolName;
        changed = true;
    }
    if (String(chip.dataset.ceoOwner || "") !== "ledger") {
        chip.dataset.ceoOwner = "ledger";
        changed = true;
    }
    if (String(chip.dataset.toolKey || "") !== toolKey) {
        chip.dataset.toolKey = toolKey;
        changed = true;
    }
    if (String(chip.dataset.traceStatus || "") !== String(model.normalizedStatus || "")) {
        chip.dataset.traceStatus = String(model.normalizedStatus || "");
        changed = true;
    }
    const titleAttr = String(model.titleAttr || "");
    if (titleAttr) chip.setAttribute("title", titleAttr);
    else chip.removeAttribute("title");
    const label = chip.querySelector(".task-trace-round-chip-label");
    if (label instanceof HTMLElement) {
        const iconSignature = JSON.stringify([model.leadingIcon, model.kindIcon]);
        if (String(chip.__ceoIconSignature || "") !== iconSignature) {
            if (chip.__ceoIconSignature !== undefined) {
                label.innerHTML = roundToolChipLabelHtml(model);
                iconsChanged = true;
                changed = true;
            }
            chip.__ceoIconSignature = iconSignature;
        }
        const title = label.querySelector(".task-trace-round-chip-title");
        if (title instanceof HTMLElement && String(title.textContent || "") !== String(model.titleText || "")) {
            title.textContent = String(model.titleText || "");
            changed = true;
        }
    }
    return { changed, iconsChanged };
}

function ceoToolRailPatchThinking(roundEl, round) {
    const thinkingText = typeof taskRoundThinkingText === "function" ? taskRoundThinkingText(round?.thinking) : "";
    const existing = ceoToolRailDirectChild(roundEl, "task-trace-round-thinking");
    if (!thinkingText) {
        if (existing) {
            existing.remove();
            return true;
        }
        return false;
    }
    if (existing instanceof HTMLElement) {
        if (String(existing.textContent || "") === thinkingText) return false;
        existing.textContent = thinkingText;
        return true;
    }
    const thinking = document.createElement("div");
    thinking.className = "task-trace-round-thinking";
    thinking.textContent = thinkingText;
    roundEl.appendChild(thinking);
    return true;
}

function ceoToolRailPatchGroup(group, model) {
    const step = model.step;
    const bare = !!step?.bare;
    if (bare !== !!group.classList.contains("task-trace-step--bare")) return null;
    let changed = false;
    const dataClasses = ceoToolRailGroupClasses(step, model.extraClass);
    if (JSON.stringify(group.__ceoDataClasses || []) !== JSON.stringify(dataClasses)) {
        ceoToolRailSetDataClasses(group, dataClasses);
        changed = true;
    }
    if (String(group.dataset.traceKey || "") !== model.key) {
        group.dataset.traceKey = model.key;
        changed = true;
    }
    if (!bare) {
        const titleEl = group.querySelector(".interaction-step-title");
        if (!(titleEl instanceof HTMLElement)) return null;
        const turnText = String(step?.turnText || "").trim();
        const hasTurnMarkup = !!titleEl.querySelector(".task-trace-turn-plain");
        if (Boolean(turnText) !== hasTurnMarkup) return null;
        if (turnText) {
            const plain = titleEl.querySelector(".task-trace-turn-plain");
            const markdown = titleEl.querySelector(".task-trace-turn-md");
            if (!(plain instanceof HTMLElement) || !(markdown instanceof HTMLElement)) return null;
            if (String(plain.textContent || "") !== String(step?.title || "")) {
                plain.textContent = String(step?.title || "");
                changed = true;
            }
            if (String(group.__ceoTurnText || "") !== turnText) {
                markdown.innerHTML = typeof renderMarkdown === "function" ? renderMarkdown(turnText) : turnText;
                group.__ceoTurnText = turnText;
                changed = true;
            }
            titleEl.setAttribute("title", turnText);
        } else {
            if (String(titleEl.textContent || "") !== String(step?.title || "")) {
                titleEl.textContent = String(step?.title || "");
                changed = true;
            }
            titleEl.removeAttribute("title");
        }
        const status = group.querySelector(".interaction-step-status");
        if (status instanceof HTMLElement) {
            const label = String(step?.statusLabel || "").trim() || traceStatusLabel(step?.status);
            if (String(status.textContent || "") !== label) {
                status.textContent = label;
                changed = true;
            }
        }
    }
    return { changed, body: ceoToolRailRoundParent(group) };
}

function ceoToolRailChipIdentity(chip, roundKey, occurrence = 0) {
    const callKey = ceoToolRailCallKey(chip?.dataset?.toolCallId || "");
    if (callKey) return `call:${callKey}`;
    return `fallback:${roundKey}:${String(chip?.dataset?.toolName || "").trim()}:${occurrence}`;
}

function ceoToolRailIndexRound(roundEl) {
    const host = roundEl?.classList?.contains?.("task-trace-round-tools")
        ? roundEl
        : ceoToolRailDirectChild(roundEl, "task-trace-round-tools");
    const strip = ceoToolRailDirectChild(host, "task-trace-round-strip");
    const panelsHost = ceoToolRailDirectChild(host, "task-trace-round-panels");
    if (!(host instanceof HTMLElement) || !(strip instanceof HTMLElement) || !(panelsHost instanceof HTMLElement)) return null;
    const chips = new Map();
    const panels = new Map();
    const fallbackOccurrences = new Map();
    for (const chip of ceoToolRailDirectChildren(strip, "task-trace-round-chip")) {
        const toolName = String(chip.dataset.toolName || "").trim();
        const occurrence = fallbackOccurrences.get(toolName) || 0;
        fallbackOccurrences.set(toolName, occurrence + 1);
        const identity = ceoToolRailChipIdentity(chip, String(roundEl.dataset.roundKey || ""), occurrence);
        if (!identity || chips.has(identity)) return null;
        chips.set(identity, chip);
    }
    for (const panel of ceoToolRailDirectChildren(panelsHost, "task-trace-round-panel")) {
        const toolKey = String(panel.dataset.toolKey || "");
        if (!toolKey || panels.has(toolKey)) return null;
        panels.set(toolKey, panel);
    }
    return { host, strip, panelsHost, chips, panels };
}

function ceoToolRailCreatedTools(root) {
    return Array.from(root?.querySelectorAll?.(".task-trace-round-chip") || []).map((chip) => ({
        chip,
        panel: Array.from(root.querySelectorAll(".task-trace-round-panel"))
            .find((panel) => String(panel.dataset.toolKey || "") === String(chip.dataset.toolKey || "")) || null,
        host: chip.closest(".task-trace-round-tools"),
    }));
}

function ceoToolRailOrder(parent, desired, className) {
    let changed = false;
    desired.forEach((node, index) => {
        const modelChildren = ceoToolRailDirectChildren(parent, className);
        if (modelChildren[index] === node) return;
        const reference = modelChildren[index]
            || Array.from(parent.children || []).find((child) => (
                !child.classList?.contains?.(className)
                && !child.classList?.contains?.("task-trace-live-steps")
            ))
            || null;
        parent.insertBefore(node, reference);
        changed = true;
    });
    return changed;
}

function ceoToolRailOrderRounds(parent, desired) {
    const initial = ceoToolRailRoundChildren(parent);
    if (initial.some((node) => node.dataset.ceoAdopted === "true" && node.parentElement !== parent)) return false;
    let changed = false;
    desired.forEach((node, index) => {
        const current = ceoToolRailRoundChildren(parent);
        if (current[index] === node) return;
        const currentAtIndex = current[index];
        if (currentAtIndex && currentAtIndex.parentElement !== parent) {
            desired.forEach((desiredNode) => parent.appendChild(desiredNode));
            changed = true;
            return;
        }
        const modelNodes = new Set(current);
        // 在飞车道不当作「插到它前面」的参照：容器自己按孪生轮次落位，拿它当参照会把
        // 后来的账本轮次顶到在飞调用上面（先发生的调用反而显示在下面）。
        const reference = currentAtIndex
            || Array.from(parent.children || []).find((child) => (
                !modelNodes.has(child)
                && !child?.classList?.contains?.("task-trace-live-steps")
                && !ceoToolRailDirectChildren(child, "task-trace-round-group").length
            ))
            || null;
        parent.insertBefore(node, reference);
        changed = true;
    });
    return changed;
}

function ceoToolRailContainsProtected(node, protectedNode) {
    return !!protectedNode && (node === protectedNode || node.contains?.(protectedNode));
}

function ceoToolRailReuseProtectedGroup(protectedNode, groupModel) {
    if (!(protectedNode instanceof HTMLElement) || !groupModel?.step?.bare) return null;
    if (protectedNode.classList.contains("task-trace-step")) return null;
    const fresh = ceoToolRailElementFromHtml(renderTraceStep({
        ...groupModel.step,
        open: groupModel.open,
        extraClass: groupModel.extraClass,
    }));
    if (!(fresh instanceof HTMLElement)) return null;
    const createdTools = ceoToolRailCreatedTools(fresh);
    protectedNode.classList.add("task-trace-step", "task-trace-step--bare");
    protectedNode.dataset.traceKey = groupModel.key;
    const reference = Array.from(protectedNode.children || [])
        .find((child) => child?.classList?.contains?.("task-trace-live-round")) || null;
    Array.from(fresh.children || []).forEach((child) => protectedNode.insertBefore(child, reference));
    return { group: protectedNode, createdTools };
}

function reconcileCeoToolRail(listEl, descriptors = [], { interruptedMarker = false, protectedNode = null } = {}) {
    if (!(listEl instanceof HTMLElement)) return null;
    const model = ceoToolRailBuildModel(descriptors, { interruptedMarker });
    if (!model) return null;
    const result = {
        changed: false,
        createdGroups: [],
        createdTools: [],
        createdPanels: [],
        iconsChanged: false,
    };
    const existingGroups = new Map();
    for (const group of ceoToolRailDirectChildren(listEl, "task-trace-step")) {
        const key = String(group.dataset.traceKey || "");
        if (!key || existingGroups.has(key)) return null;
        existingGroups.set(key, group);
    }
    const desiredGroupKeys = new Set(model.map((group) => group.key));
    for (const [key, group] of existingGroups) {
        if (desiredGroupKeys.has(key)) continue;
        if (ceoToolRailContainsProtected(group, protectedNode)) return null;
        group.remove();
        existingGroups.delete(key);
        result.changed = true;
    }
    const desiredGroups = [];
    for (const groupModel of model) {
        let group = existingGroups.get(groupModel.key);
        if (!(group instanceof HTMLElement)) {
            const reused = protectedNode?.parentElement === listEl
                ? ceoToolRailReuseProtectedGroup(protectedNode, groupModel)
                : null;
            group = reused?.group || ceoToolRailElementFromHtml(renderTraceStep({
                ...groupModel.step,
                open: groupModel.open,
                extraClass: groupModel.extraClass,
            }));
            if (!(group instanceof HTMLElement)) return null;
            result.changed = true;
            const createdTools = reused?.createdTools || ceoToolRailCreatedTools(group);
            createdTools.forEach((created) => {
                result.createdTools.push(created);
                if (created.panel) result.createdPanels.push(created.panel);
            });
            if (!reused) result.createdGroups.push(group);
        }
        const groupPatch = ceoToolRailPatchGroup(group, groupModel);
        if (!groupPatch?.body) return null;
        result.changed = result.changed || groupPatch.changed;
        const roundParent = groupPatch.body;
        const existingRounds = new Map();
        for (const roundEl of ceoToolRailRoundChildren(roundParent)) {
            const key = String(roundEl.dataset.roundKey || "");
            if (!key || existingRounds.has(key)) return null;
            existingRounds.set(key, roundEl);
        }
        const desiredRoundKeys = new Set(groupModel.rounds.map((round) => round.roundKey));
        for (const [key, roundEl] of existingRounds) {
            if (desiredRoundKeys.has(key)) continue;
            if (ceoToolRailContainsProtected(roundEl, protectedNode)) return null;
            roundEl.remove();
            existingRounds.delete(key);
            result.changed = true;
        }
        const desiredRounds = [];
        for (const roundModel of groupModel.rounds) {
            let roundEl = existingRounds.get(roundModel.roundKey);
            if (!(roundEl instanceof HTMLElement)) {
                roundEl = ceoToolRailElementFromHtml(renderTurnRoundBlock(roundModel.round));
                if (!(roundEl instanceof HTMLElement)) return null;
                result.changed = true;
                ceoToolRailCreatedTools(roundEl).forEach((created) => {
                    result.createdTools.push(created);
                    if (created.panel) result.createdPanels.push(created.panel);
                });
            }
            if (String(roundEl.dataset.roundKey || "") !== roundModel.roundKey) {
                roundEl.dataset.roundKey = roundModel.roundKey;
                result.changed = true;
            }
            if (ceoToolRailPatchThinking(roundEl, roundModel.round)) result.changed = true;
            const indexed = ceoToolRailIndexRound(roundEl);
            if (!indexed) return null;
            const desiredTools = new Map();
            for (const toolModel of roundModel.tools) {
                if (desiredTools.has(toolModel.identity)) return null;
                desiredTools.set(toolModel.identity, toolModel);
            }
            for (const [identity, chip] of indexed.chips) {
                if (desiredTools.has(identity)) continue;
                const panel = indexed.panels.get(String(chip.dataset.toolKey || ""));
                const removedToolKey = String(chip.dataset.toolKey || "");
                chip.remove();
                panel?.remove();
                if (String(indexed.host.dataset.activeToolKey || "") === removedToolKey) {
                    setTraceRoundActiveTool(indexed.host, "", { reason: "restore" });
                }
                indexed.chips.delete(identity);
                indexed.panels.delete(removedToolKey);
                result.changed = true;
            }
            const desiredChips = [];
            const desiredPanels = [];
            for (const toolModel of roundModel.tools) {
                let chip = indexed.chips.get(toolModel.identity);
                let panel = chip ? indexed.panels.get(String(chip.dataset.toolKey || "")) : null;
                const previousToolKey = String(chip?.dataset?.toolKey || "");
                if (!(chip instanceof HTMLElement) || !(panel instanceof HTMLElement)) {
                    chip = ceoToolRailElementFromHtml(renderExecutionRoundToolChip(roundModel.renderRound, toolModel.tool, toolModel.toolIndex));
                    panel = ceoToolRailElementFromHtml(renderExecutionRoundToolPanel(roundModel.renderRound, toolModel.tool, toolModel.toolIndex));
                    if (!(chip instanceof HTMLElement) || !(panel instanceof HTMLElement)) return null;
                    indexed.strip.appendChild(chip);
                    indexed.panelsHost.appendChild(panel);
                    result.createdTools.push({ chip, panel, host: indexed.host });
                    result.createdPanels.push(panel);
                    result.changed = true;
                }
                const wasActive = previousToolKey && String(indexed.host.dataset.activeToolKey || "") === previousToolKey;
                const chipPatch = ceoToolRailPatchChip(chip, toolModel.tool, toolModel.toolKey);
                const panelPatch = ceoToolRailPatchPanel(panel, toolModel.tool, roundModel.renderRound, toolModel.toolKey, toolModel.toolIndex);
                if (!panelPatch) return null;
                result.changed = result.changed || chipPatch.changed || panelPatch.changed;
                result.iconsChanged = result.iconsChanged || chipPatch.iconsChanged || panelPatch.iconsChanged;
                if (panelPatch.hydrate && !result.createdPanels.includes(panel)) result.createdPanels.push(panel);
                if (wasActive && previousToolKey !== toolModel.toolKey) {
                    setTraceRoundActiveTool(indexed.host, toolModel.toolKey, { reason: "restore" });
                }
                desiredChips.push(chip);
                desiredPanels.push(panel);
            }
            if (ceoToolRailOrder(indexed.strip, desiredChips, "task-trace-round-chip")) result.changed = true;
            if (ceoToolRailOrder(indexed.panelsHost, desiredPanels, "task-trace-round-panel")) result.changed = true;
            desiredRounds.push(roundEl);
        }
        if (ceoToolRailOrderRounds(roundParent, desiredRounds)) result.changed = true;
        desiredGroups.push(group);
    }
    if (!desiredGroups.length && model.length) return null;
    if (ceoToolRailOrder(listEl, desiredGroups, "task-trace-step")) result.changed = true;
    return result;
}
