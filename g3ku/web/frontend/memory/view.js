// 记忆页视图层：三列卡片、note/详情预览、记忆浏览器与删除/编辑弹窗。
// 状态由 memory/store.js 维护，写路径在 memory/actions.js。

function memoryStatusLabel(status) {
    const normalized = String(status || "").trim().toLowerCase();
    if (normalized === "processing") return "处理中";
    return "待处理";
}

function memoryOpLabel(op) {
    return String(op || "").trim().toLowerCase() === "delete" ? "删除" : "增加";
}

function memoryFailedCategoryLabel(item) {
    const normalized = String(item?.category || "").trim().toLowerCase();
    if (normalized === "provider_error") return "provider 瞬时错误";
    if (normalized === "window_refusal") return "超窗拒发";
    if (normalized === "protocol") return "协议违规";
    if (normalized === "capacity") return "库容不下";
    if (normalized === "capacity_noop") return "归并未受理";
    if (normalized === "agent_fault") return "写入形状故障";
    return normalized || "未知类别";
}

function memoryFailedAutoRetryHint(item) {
    const normalized = String(item?.category || "").trim().toLowerCase();
    if (normalized === "provider_error") return "队列下一次成功处理后自动重排队尾";
    if (normalized === "window_refusal") return "载荷变小或模型窗口调大后手动重试";
    if (normalized === "capacity") return "整理出空间后手动重试；这条批次的原文完整保留在这里";
    if (normalized === "capacity_noop") return "放弃它才会重新允许对同一批记忆排归并";
    if (normalized === "agent_fault") return "手动重试会重新问一次模型；不随队列成功自动重排";
    return "仅支持手动重试";
}

function memoryPayloadBlockFromText(text, charCount, requestId, index) {
    const value = String(text || "");
    const total = Number(charCount ?? value.length) || value.length;
    if (!value.trim() && !total) return null;
    // 首屏永远从第 1 个字符起投，续读才由响应里实际交付的 end_char 推进。
    return {
        requestId: String(requestId || `#${index + 1}`).trim(),
        text: value,
        startChar: 1,
        endChar: value.length,
        charCount: total,
        truncated: value.length < total,
    };
}

function memoryPayloadBlocksFromRecord(source, kind) {
    if (kind === "failed") {
        return (Array.isArray(source?.items) ? source.items : [])
            .map((item, index) => memoryPayloadBlockFromText(
                item?.payload_text, item?.payload_char_count, item?.request_id, index,
            ))
            .filter(Boolean);
    }
    if (kind === "processed") {
        const texts = Array.isArray(source?.payload_texts) ? source.payload_texts : [];
        const counts = Array.isArray(source?.payload_char_counts) ? source.payload_char_counts : [];
        const ids = Array.isArray(source?.request_ids) ? source.request_ids : [];
        return texts
            .map((text, index) => memoryPayloadBlockFromText(text, counts[index], ids[index], index))
            .filter(Boolean);
    }
    if (kind === "queue") {
        return [memoryPayloadBlockFromText(
            source?.payload_text, source?.payload_char_count, source?.request_id, 0,
        )].filter(Boolean);
    }
    return [];
}

function memoryPayloadRangeText({ startChar = 1, endChar = 0, charCount = 0 } = {}) {
    if (!charCount) return "无正文";
    if (endChar >= charCount) return `全文 ${charCount} 字符已全部显示`;
    return `已显示第 ${startChar}–${endChar} 字符 / 共 ${charCount} 字符`;
}

function renderMemoryPayloadBlocks(blocks, kind, key) {
    return blocks.map((block) => `
        <div class="memory-detail-payload-item" data-memory-payload-item data-payload-kind="${esc(kind)}" data-payload-key="${esc(key)}" data-request-id="${esc(block.requestId)}" data-start-char="${block.startChar}" data-end-char="${block.endChar}" data-char-count="${block.charCount}">
            <div class="memory-detail-payload-head">
                <span class="memory-detail-payload-request">${esc(block.requestId)}</span>
                <span class="memory-detail-payload-range">${esc(memoryPayloadRangeText(block))}</span>
            </div>
            <div class="memory-detail-payload-text">${renderMemoryTextWithNoteRefs(block.text)}</div>
            ${block.truncated ? '<button type="button" class="toolbar-btn ghost memory-detail-payload-more" data-memory-payload-more>取全文</button>' : ""}
        </div>
    `).join("");
}

async function loadMoreMemoryPayloadBlock(button) {
    if (!(button instanceof HTMLElement)) return;
    const item = typeof button.closest === "function" ? button.closest("[data-memory-payload-item]") : null;
    if (!item) return;
    const kind = String(item.dataset.payloadKind || "").trim();
    const key = String(item.dataset.payloadKey || "").trim();
    const charCount = Number(item.dataset.charCount || 0);
    const previousEnd = Number(item.dataset.endChar || 0);
    const startChar = previousEnd + 1;
    if (!kind || !key || startChar > charCount) {
        button.hidden = true;
        return;
    }
    button.disabled = true;
    try {
        const payload = typeof ApiClient?.getMemoryPayload === "function"
            ? await ApiClient.getMemoryPayload({
                kind,
                key,
                requestId: String(item.dataset.requestId || "").trim(),
                startChar,
                domain: memoryRowDomainKey(kind, key),
            })
            : null;
        const chunk = payload?.item || {};
        const text = String(chunk.text || "");
        const deliveredEnd = Number(chunk.end_char || 0);
        if (text && item.querySelector(".memory-detail-payload-text")) {
            // 只往这一条的正文尾部追加：整块重绘会把用户的滚动位置打回顶部。
            item.querySelector(".memory-detail-payload-text").insertAdjacentHTML("beforeend", renderMemoryTextWithNoteRefs(text));
        }
        const advanced = deliveredEnd > previousEnd;
        if (advanced) item.dataset.endChar = String(deliveredEnd);
        const range = item.querySelector(".memory-detail-payload-range");
        if (range) {
            range.textContent = memoryPayloadRangeText({
                startChar: Number(item.dataset.startChar || 1),
                endChar: Number(item.dataset.endChar || 0),
                charCount,
            });
        }
        // 推进不了就收口：再点一次只会拿回同一段（与内容车道续读判据一致）。
        button.hidden = !(advanced && deliveredEnd < charCount);
        button.disabled = false;
    } catch (error) {
        button.disabled = false;
        showToast({
            title: "取全文失败",
            text: String(error?.message || error || "未知错误").slice(0, 160),
            kind: "error",
            durationMs: 5000,
        });
    }
}

function memoryProcessedOpKinds(item) {
    if (memoryProcessedIsNoChange(item)) return [];
    const kinds = [];
    const pushKind = (kind) => {
        if (MEMORY_OP_KINDS[kind] && !kinds.includes(kind)) kinds.push(kind);
    };
    for (const change of memoryProcessedStructuredChanges(item)) {
        pushKind(String(change?.type || "").trim().toLowerCase());
    }
    if (kinds.length) return kinds;
    const requestOps = [item?.source_op, item?.op]
        .map((value) => String(value || "").trim().toLowerCase());
    if (requestOps.includes("delete")) return ["delete"];
    const writeMode = String(item?.write_mode || "").trim().toLowerCase();
    if (writeMode === "add") return ["add"];
    if (writeMode === "rewrite") return ["rewrite"];
    if (writeMode === "mixed") return ["add", "rewrite"];
    if (requestOps.includes("write")) return ["add"];
    return [];
}

function memoryProcessedNoopReason(item) {
    const reason = String(item?.noop_reason || item?.already_satisfied || "").trim();
    if (reason) return reason;
    // 容量停车的"原因"就是它停在哪一级：不显示出来，操作员看到的就是一条没头没尾的记录。
    if (String(item?.status || "").trim().toLowerCase() === "parked") {
        return String(item?.discard_reason || item?.error || "").trim();
    }
    return "";
}

function memoryProcessedChangePreview(item) {
    return String(item?.change_preview || item?.document_preview || "").trim();
}

function memoryAttemptedChainText(item) {
    const refs = (Array.isArray(item?.attempted_model_chain) ? item.attempted_model_chain : [])
        .map((ref) => String(ref || "").trim())
        .filter(Boolean);
    return refs.length ? refs.join(" -> ") : "-";
}

function memoryUsageCountedRequestText(item) {
    // 请求数＝把 token 交进这一批 usage 账的那几发，与同一张抽屉里的 输入/输出 同源：
    // 没发出去的（预检拒发）与回了账外错误的都不算。
    const count = item?.usage_counted_requests;
    return Number.isFinite(count) ? String(count) : "-";
}

function memoryMergedRequestCount(item) {
    // 合并条数＝并入这一批的队列请求条数，与「请求数」（模型发数）是两回事：一批可以
    // 合并 8 条要求却只发 2 次模型。单条批次不显示，免得每条记录都挂一颗无信息的徽标。
    const count = Number(item?.request_count);
    return Number.isFinite(count) && count > 1 ? count : 0;
}

function renderMemoryMergedChip(item) {
    const count = memoryMergedRequestCount(item);
    if (!count) return "";
    return `<span class="memory-merged-chip" title="这一批合并了 ${count} 条队列请求">合并 ${count} 条</span>`;
}

function memoryProcessedDurationText(item) {
    let ms = Number(item?.processing_duration_ms);
    if (!Number.isFinite(ms) || ms < 0) {
        const start = Date.parse(String(item?.started_at || ""));
        const end = Date.parse(String(item?.processed_at || ""));
        ms = Number.isFinite(start) && Number.isFinite(end) ? Math.max(end - start, 0) : null;
    }
    if (ms === null || !Number.isFinite(ms)) return "-";
    const totalSeconds = Math.max(0, Math.round(ms / 1000));
    if (totalSeconds < 1) return "不到 1 秒";
    if (totalSeconds < 60) return `${totalSeconds} 秒`;
    if (totalSeconds < 3600) {
        const minutes = Math.floor(totalSeconds / 60);
        const seconds = totalSeconds % 60;
        return seconds ? `${minutes} 分 ${seconds} 秒` : `${minutes} 分`;
    }
    const hours = Math.floor(totalSeconds / 3600);
    const minutes = Math.floor((totalSeconds % 3600) / 60);
    return minutes ? `${hours} 时 ${minutes} 分` : `${hours} 时`;
}

function memoryProcessedIsNoChange(item) {
    const normalized = String(item?.status || "").trim().toLowerCase();
    // 容量停车那一级一行都没写：载荷原文留在失败区，台账这行只是把"停在哪一级"记下来。
    if (normalized === "discarded" || normalized === "parked") return true;
    return !!memoryProcessedNoopReason(item);
}

function memoryProcessedStatusLabel(item) {
    const normalizedStatus = String(item?.status || "").trim().toLowerCase();
    // 停下来的批次既不写变更也不是"看过决定不写"：状态位要说清它停在梯子的哪一级。
    if (normalizedStatus === "parked") return "已停车";
    if (normalizedStatus === "partially_applied") return "部分应用";
    if (memoryProcessedIsNoChange(item)) return "无变更";
    const normalized = normalizedStatus;
    if (normalized === "discarded") return "已废弃";
    if (normalized === "applied") return "已应用";
    return normalized || "已处理";
}

function memoryProcessedOpLabel(item) {
    if (memoryProcessedIsNoChange(item)) return "保持";
    const kinds = memoryProcessedOpKinds(item);
    if (kinds.length) return kinds.map((kind) => MEMORY_OP_KINDS[kind].label).join(" / ");
    return memoryProcessedStatusLabel(item);
}

function memoryIsDreamItem(item) {
    const op = String(item?.op || item?.source_op || "").trim().toLowerCase();
    return op === "dream";
}

function memoryDreamScopeOf(item) {
    const scope = item?.dream_scope;
    return scope && typeof scope === "object" ? scope : null;
}

function memoryDreamReasonLabel(reason) {
    const normalized = String(reason || "").trim().toLowerCase();
    if (normalized === "change_threshold") return "阈值触发";
    if (normalized === "time_fallback") return "时间兜底";
    if (normalized === "manual") return "手动触发";
    if (normalized === "recent_revision_family") return "最近修订族";
    if (normalized === "doctor_findings") return "医生问题族";
    if (normalized === "note_round_robin") return "note 轮转";
    return normalized || "整理";
}

function memoryDreamIsFullScope(scope) {
    return String(scope?.mode || "").trim().toLowerCase() === "full";
}

function renderMemoryDreamPlanChip(item) {
    if (!memoryIsDreamItem(item)) return "";
    const summary = item?.dream_plan_summary;
    if (!summary || typeof summary !== "object") return "";
    const total = Number(summary.groups_total || 0) || 0;
    const applied = Number(summary.groups_applied || 0) || 0;
    const failed = Number(summary.groups_failed || 0) || 0;
    const skipped = Number(summary.groups_skipped || 0) || 0;
    const notAttempted = Number(summary.groups_not_attempted || 0) || 0;
    const label = total > 0 ? `整理组 ${applied}/${total}` : "全量审查完成";
    const parts = [];
    if (failed > 0) parts.push(`${failed} 组失败`);
    if (notAttempted > 0) parts.push(`${notAttempted} 组未执行`);
    if (skipped > 0) parts.push(`${skipped} 组跳过`);
    const title = parts.length ? parts.join(" / ") : "本轮计划已处理";
    return `<span class="memory-merged-chip" title="${esc(title)}">${esc(label)}</span>`;
}

function memoryDreamTriggerLabel(item) {
    const triggers = [
        String(item?.trigger_source || "").trim().toLowerCase(),
        ...(Array.isArray(item?.trigger_sources) ? item.trigger_sources : [])
            .map((value) => String(value || "").trim().toLowerCase()),
    ];
    if (triggers.includes("dream_cli")) return "手动整理";
    if (triggers.includes("dream_scheduler")) return "自动调度";
    return "整理";
}

function renderMemoryDreamScope(scope, triggerLabel) {
    if (!scope) return "";
    if (memoryDreamIsFullScope(scope)) {
        const memoryCount = Number(scope.memory_count || 0) || 0;
        const noteCount = Number(scope.note_count || 0) || 0;
        return `<div class="memory-dream-scope">
            <div class="memory-dream-scope-head">
                <span class="memory-dream-trigger">${esc(triggerLabel || "整理")}</span>
                <span class="memory-dream-reason">触发原因：${esc(memoryDreamReasonLabel(scope.reason))}</span>
            </div>
            <div class="memory-dream-row">
                <div class="memory-dream-row-head"><span class="memory-dream-line">全量整理</span></div>
                <div class="memory-dream-body">核对 ${memoryCount} 条常驻记忆 / ${noteCount} 份笔记</div>
            </div>
        </div>`;
    }
    const memories = Array.isArray(scope.memories) ? scope.memories : [];
    const notes = Array.isArray(scope.notes) ? scope.notes : [];
    const head = `
        <div class="memory-dream-scope-head">
            <span class="memory-dream-trigger">${esc(triggerLabel || "整理")}</span>
            <span class="memory-dream-reason">选择依据：${esc(memoryDreamReasonLabel(scope.reason))}</span>
        </div>`;
    const rows = memories.map((memory) => {
        const line = Number.isFinite(memory?.line) && memory.line
            ? `第 ${memory.line} 行`
            : (memory?.missing ? "已删除" : (memory?.retired_into ? `已退场→${memory.retired_into}` : "不在常驻块"));
        const noteChip = memory?.note_ref ? renderMemoryNoteOwnershipChip(memory.note_ref) : "";
        const body = String(memory?.body || memory?.minimal_memory || "").trim();
        return `
            <div class="memory-dream-row">
                <div class="memory-dream-row-head"><span class="memory-dream-line">${esc(line)}</span>${noteChip}</div>
                <div class="memory-dream-body">${esc(body) || "（无正文）"}</div>
            </div>`;
    }).join("");
    const noteList = notes.length
        ? `<div class="memory-dream-notes"><span class="memory-dream-notes-label">关联 note：</span>${notes.map((note) => renderMemoryNoteOwnershipChip(note.ref)).join("")}</div>`
        : "";
    return `<div class="memory-dream-scope">${head}${rows || '<div class="empty-state compact">这一簇没有记忆行。</div>'}${noteList}</div>`;
}

function renderMemoryNoteRefChip(noteRef) {
    noteRef = String(noteRef || "").trim();
    if (!noteRef) return "";
    return `<button type="button" class="memory-note-ref-trigger" data-memory-note-ref="${esc(noteRef)}">ref:${esc(noteRef)}</button>`;
}

function renderMemoryDowngradedChip(isCompressed) {
    // 页面显示的正文永远是 `memory_body` 全文，这一颗标记说的才是"模型现在看到的其实是
    // 那行最小摘要"——两件事都真，缺一颗就会让人以为改的就是上下文里的样子。
    if (!isCompressed) return "";
    return '<span class="memory-downgraded-chip">上下文里只显示摘要</span>';
}

function renderMemoryNoteOwnershipChip(noteRef) {
    // 归属来自 `note_ref` 列，不是从正文里正则出来的：常驻行现在只展示句柄，扫文本会把
    // 已经不存在的关系当成缺关系。退场行不进这张表，所以不需要 consolidated_into 兜底。
    noteRef = String(noteRef || "").trim();
    if (!noteRef) return "";
    return `<button type="button" class="memory-note-ref-trigger memory-note-ownership-chip" data-memory-note-ref="${esc(noteRef)}">note:${esc(noteRef)}</button>`;
}

function renderMemoryNoteHandleChip(token, rawText) {
    token = String(token || "").trim();
    if (!token) return "";
    const label = String(rawText || token).trim();
    return `<button type="button" class="memory-note-ref-trigger memory-note-ownership-chip" data-memory-note-ref="${esc(token)}">${esc(label)}</button>`;
}

function renderMemoryTextWithNoteTokens(text) {
    const value = String(text || "");
    if (!value) return "";
    NOTE_TOKEN_RE.lastIndex = 0;
    let cursor = 0;
    let html = "";
    let match = NOTE_TOKEN_RE.exec(value);
    while (match) {
        const token = String(match[1] || match[2] || match[3] || "").trim();
        const matchIndex = Number(match.index || 0);
        const matchText = String(match[0] || "");
        html += esc(value.slice(cursor, matchIndex));
        html += token ? renderMemoryNoteHandleChip(token, matchText) : esc(matchText);
        cursor = matchIndex + matchText.length;
        match = NOTE_TOKEN_RE.exec(value);
    }
    NOTE_TOKEN_RE.lastIndex = 0;
    html += esc(value.slice(cursor));
    return html;
}

// note 正文是 Markdown：只读预览按 Markdown 排版，正文里的 note 句柄仍画成可点 chip。
// 句柄先换成占位符、渲染完再回填：渲染器会转义文本，直接拿 HTML 去正则替换会误伤
// 标签与属性。代码区（围栏块 / 行内代码）里的句柄只是示例文字，原样保留。
// 句柄占位符用 U+E001，与行内 Markdown 的 token 标记（U+E000）分开：后者会在
// renderInlineMarkdown 结算时被清掉，共用会把 chip 一起清没。
const MEMORY_NOTE_PLACEHOLDER_RE = /\uE001h(\d+)\uE001/g;

function memoryNoteMarkdownWithHandles(value) {
    const source = String(value || "");
    const tokens = [];
    let prepared = "";
    let index = 0;
    while (index < source.length) {
        if (source.startsWith("```", index)) {
            const fenceEnd = source.indexOf("```", index + 3);
            const stop = fenceEnd === -1 ? source.length : fenceEnd + 3;
            prepared += source.slice(index, stop);
            index = stop;
            continue;
        }
        if (source[index] === "`") {
            const lineEnd = source.indexOf("\n", index);
            const codeEnd = source.indexOf("`", index + 1);
            if (codeEnd !== -1 && (lineEnd === -1 || codeEnd < lineEnd)) {
                prepared += source.slice(index, codeEnd + 1);
                index = codeEnd + 1;
                continue;
            }
        }
        NOTE_TOKEN_RE.lastIndex = index;
        const match = NOTE_TOKEN_RE.exec(source);
        if (match && match.index === index) {
            const raw = String(match[0] || "");
            const token = String(match[1] || match[2] || match[3] || "").trim();
            tokens.push(token ? renderMemoryNoteHandleChip(token, raw) : esc(raw));
            prepared += `\uE001h${tokens.length - 1}\uE001`;
            index += raw.length;
            continue;
        }
        NOTE_TOKEN_RE.lastIndex = 0;
        prepared += source[index];
        index += 1;
    }
    NOTE_TOKEN_RE.lastIndex = 0;
    return { prepared, tokens };
}

function renderMemoryNoteBodyHtml(text) {
    const value = String(text || "");
    if (!value.trim()) return esc("当前 note 没有正文。");
    if (typeof renderMarkdown !== "function") return renderMemoryTextWithNoteTokens(value);
    const { prepared, tokens } = memoryNoteMarkdownWithHandles(value);
    return renderMarkdown(prepared).replace(
        MEMORY_NOTE_PLACEHOLDER_RE,
        (_match, index) => tokens[Number(index)] || "",
    );
}

function renderMemoryNoteRefList(noteRefs) {
    const items = [...new Set((Array.isArray(noteRefs) ? noteRefs : [])
        .map((item) => String(item || "").trim())
        .filter(Boolean))];
    if (!items.length) return "-";
    return `<span class="memory-note-ref-list">${items.map((noteRef) => renderMemoryNoteRefChip(noteRef)).join("")}</span>`;
}

function renderMemoryTextWithNoteRefs(text) {
    const value = String(text || "");
    if (!value) return "";
    NOTE_REF_RE.lastIndex = 0;
    let cursor = 0;
    let html = "";
    let match = NOTE_REF_RE.exec(value);
    while (match) {
        const matchIndex = Number(match.index || 0);
        const matchText = String(match[0] || "");
        const noteRef = String(match[1] || "").trim();
        html += esc(value.slice(cursor, matchIndex));
        html += renderMemoryNoteRefChip(noteRef);
        cursor = matchIndex + matchText.length;
        match = NOTE_REF_RE.exec(value);
    }
    NOTE_REF_RE.lastIndex = 0;
    html += esc(value.slice(cursor));
    return html;
}

function memoryProcessedStructuredChanges(item) {
    return Array.isArray(item?.changes) ? item.changes : [];
}

function tokenizeMemoryChangeText(text) {
    const tokens = [];
    const pattern = /ref:note_[a-z0-9_]+|\s+|[a-zA-Z0-9_]+|[^\s]/g;
    let match = null;
    while ((match = pattern.exec(String(text || ""))) !== null) tokens.push(match[0]);
    return tokens;
}

function memoryChangeDiffOps(originalTokens, modifiedTokens) {
    const m = originalTokens.length;
    const n = modifiedTokens.length;
    if (!m || !n) return null;
    if (m > MEMORY_CHANGE_DIFF_MAX_TOKENS || n > MEMORY_CHANGE_DIFF_MAX_TOKENS) return null;
    const width = n + 1;
    const table = new Uint32Array((m + 1) * width);
    for (let i = m - 1; i >= 0; i--) {
        const row = i * width;
        const nextRow = row + width;
        for (let j = n - 1; j >= 0; j--) {
            if (originalTokens[i] === modifiedTokens[j]) {
                table[row + j] = table[nextRow + j + 1] + 1;
            } else {
                table[row + j] = table[nextRow + j] >= table[row + j + 1]
                    ? table[nextRow + j]
                    : table[row + j + 1];
            }
        }
    }
    const ops = [];
    let i = 0;
    let j = 0;
    while (i < m && j < n) {
        if (originalTokens[i] === modifiedTokens[j]) {
            ops.push({ kind: "same", token: originalTokens[i] });
            i++;
            j++;
        } else if (table[(i + 1) * width + j] >= table[i * width + j + 1]) {
            ops.push({ kind: "del", token: originalTokens[i] });
            i++;
        } else {
            ops.push({ kind: "add", token: modifiedTokens[j] });
            j++;
        }
    }
    while (i < m) {
        ops.push({ kind: "del", token: originalTokens[i] });
        i++;
    }
    while (j < n) {
        ops.push({ kind: "add", token: modifiedTokens[j] });
        j++;
    }
    return ops;
}

function memoryChangeDiffSegments(originalText, modifiedText) {
    const originalTokens = tokenizeMemoryChangeText(originalText);
    const modifiedTokens = tokenizeMemoryChangeText(modifiedText);
    if (!originalTokens.length || !modifiedTokens.length) return null;
    const ops = memoryChangeDiffOps(originalTokens, modifiedTokens);
    if (!ops) return null;
    const segments = [];
    let current = null;
    for (const op of ops) {
        if (op.kind === "del") continue;
        const changed = op.kind === "add";
        if (!current || current.changed !== changed) {
            current = { changed, text: "" };
            segments.push(current);
        }
        current.text += op.token;
    }
    return segments;
}

function renderMemoryDiffHighlighted(originalText, modifiedText) {
    if (!String(originalText || "").trim() || !String(modifiedText || "").trim()) return "";
    const segments = memoryChangeDiffSegments(originalText, modifiedText);
    if (!segments || !segments.some((segment) => segment.changed)) return "";
    return segments.map((segment) => {
        if (!segment.changed) return renderMemoryTextWithNoteRefs(segment.text);
        const leading = (String(segment.text).match(/^\s+/) || [""])[0];
        const trailing = (String(segment.text).match(/\s+$/) || [""])[0];
        const core = segment.text.slice(leading.length, segment.text.length - trailing.length);
        const coreHtml = core ? renderMemoryTextWithNoteRefs(core) : "";
        return coreHtml ? `${esc(leading)}<mark class="memory-change-hl">${coreHtml}</mark>${esc(trailing)}` : "";
    }).join("");
}

function memoryChangeTypeLabel(type) {
    const normalized = String(type || "").trim().toLowerCase();
    if (normalized === "add") return "新增";
    if (normalized === "rewrite") return "修改";
    if (normalized === "delete") return "删除";
    if (normalized === "note_upsert") return "更新 Note";
    if (normalized === "note_edit") return "编辑 Note";
    if (normalized === "note_section") return "Note 段落";
    if (normalized === "note_reaped") return "回收 Note";
    if (normalized === "consolidate") return "记忆退场";
    if (normalized === "reflux") return "记忆回流";
    if (normalized === "compress_for_capacity") return "容量降级";
    return normalized || "变更";
}

function renderMemoryChangeBlock(change) {
    const type = String(change?.type || "").trim().toLowerCase();
    const typeLabel = memoryChangeTypeLabel(type);
    const memoryId = String(change?.memory_id || "").trim();
    const noteRef = String(change?.note_ref || "").trim();
    const content = String(change?.content || "");
    const original = String(change?.original_content || "");
    const originalMissing = Boolean(change?.original_missing);
    const deleteReason = String(change?.delete_reason || "").trim();

    let bodyHtml = "";
    if (type === "rewrite") {
        const originalHtml = originalMissing && !original.trim()
            ? `<div class="memory-change-text memory-change-missing">历史批次未保留原文</div>`
            : `<div class="memory-change-text">${renderMemoryTextWithNoteRefs(original) || "-"}</div>`;
        const highlightedModified = renderMemoryDiffHighlighted(original, content);
        const modifiedHtml = content.trim()
            ? (highlightedModified
                ? `<div class="memory-change-text">${highlightedModified}</div>`
                : `<div class="memory-change-text">${renderMemoryTextWithNoteRefs(content)}</div>`)
            : `<div class="memory-change-text memory-change-missing">历史批次未保留修改后内容</div>`;
        bodyHtml = `
            <div class="memory-change-compare">
                <div class="memory-change-col">
                    <div class="memory-change-col-label">原文</div>
                    ${originalHtml}
                </div>
                <div class="memory-change-col">
                    <div class="memory-change-col-label">修改后</div>
                    ${modifiedHtml}
                </div>
            </div>
        `;
    } else if (type === "delete") {
        const deletedHtml = original.trim()
            ? `<div class="memory-change-text">${renderMemoryTextWithNoteRefs(original)}</div>`
            : `<div class="memory-change-text memory-change-missing">${originalMissing ? "历史批次未保留被删内容，仅记录了 ID" : "-"}</div>`;
        const reasonHtml = deleteReason
            ? `<div class="memory-change-col-label">删除原因</div>
               <div class="memory-change-text">${renderMemoryTextWithNoteRefs(deleteReason)}</div>`
            : "";
        bodyHtml = `
            <div class="memory-change-col">
                ${reasonHtml}
                <div class="memory-change-col-label">删除的内容</div>
                ${deletedHtml}
            </div>
        `;
    } else if (type === "note_upsert") {
        bodyHtml = `
            <div class="memory-change-col">
                <div class="memory-change-col-label">Note 内容</div>
                <div class="memory-change-text">${renderMemoryTextWithNoteRefs(content) || "-"}</div>
            </div>
        `;
    } else if (type === "note_edit") {
        const applied = Boolean(change?.applied);
        const newText = String(change?.new_text || "");
        const modifiedHtml = applied
            ? (newText.trim()
                ? `<div class="memory-change-text">${renderMemoryTextWithNoteRefs(newText)}</div>`
                : `<div class="memory-change-text memory-change-missing">已删掉这段</div>`)
            : `<div class="memory-change-text memory-change-missing">未生效：${esc(String(change?.error || ""))}</div>`;
        bodyHtml = `
            <div class="memory-change-compare">
                <div class="memory-change-col">
                    <div class="memory-change-col-label">原文</div>
                    <div class="memory-change-text">${renderMemoryTextWithNoteRefs(String(change?.old_text || "")) || "-"}</div>
                </div>
                <div class="memory-change-col">
                    <div class="memory-change-col-label">改为</div>
                    ${modifiedHtml}
                </div>
            </div>
        `;
    } else if (type === "note_section") {
        const status = String(change?.status || "unknown");
        const sectionKey = String(change?.section_key || change?.section_id || "-");
        const scopeKey = String(change?.scope_key || "").trim();
        const supersededBy = String(change?.superseded_by || "").trim();
        const evidence = String(change?.evidence || "").trim();
        bodyHtml = `
            <div class="memory-change-col">
                <div class="memory-change-col-label">段落状态</div>
                <div class="memory-change-text">${esc(sectionKey)} · ${esc(status)}</div>
                ${scopeKey ? `<div class="memory-change-col-label">作用域</div><div class="memory-change-text">${esc(scopeKey)}</div>` : ""}
                ${supersededBy ? `<div class="memory-change-col-label">替代段落</div><div class="memory-change-text">${esc(supersededBy)}</div>` : ""}
                ${evidence ? `<div class="memory-change-col-label">依据</div><div class="memory-change-text">${esc(evidence)}</div>` : ""}
            </div>
        `;
    } else if (type === "category_note") {
        const edits = Array.isArray(change?.edits) ? change.edits : [];
        const editsHtml = edits.length
            ? `<div class="memory-change-col">
                   <div class="memory-change-col-label">局部改动</div>
                   ${edits.map((op) => `<div class="memory-change-text">${renderMemoryDiffHighlighted(String(op?.old_text || ""), String(op?.new_text || "")) || esc(String(op?.old_text || ""))}</div>`).join("")}
               </div>`
            : "";
        bodyHtml = `
            ${content.trim()
                ? `<div class="memory-change-col">
                       <div class="memory-change-col-label">分类 Note 内容</div>
                       <div class="memory-change-text">${renderMemoryTextWithNoteRefs(content)}</div>
                   </div>`
                : editsHtml}
        `;
    } else if (type === "compress_for_capacity") {
        // 降级只换渲染列：正文仍全量留在库里，常驻块印的是摘要那一列。
        // 两列并排就是"同一行字在上下文里外各是什么样"，省 0 字时两边一致也说得清。
        const originalHtml = original.trim()
            ? `<div class="memory-change-text">${renderMemoryTextWithNoteRefs(original)}</div>`
            : `<div class="memory-change-text memory-change-missing">历史批次未保留原文</div>`;
        const summaryHtml = content.trim()
            ? `<div class="memory-change-text">${renderMemoryTextWithNoteRefs(content)}</div>`
            : `<div class="memory-change-text memory-change-missing">历史批次未保留摘要</div>`;
        bodyHtml = `
            <div class="memory-change-compare">
                <div class="memory-change-col">
                    <div class="memory-change-col-label">原文</div>
                    ${originalHtml}
                </div>
                <div class="memory-change-col">
                    <div class="memory-change-col-label">摘要（降级后常驻块印这行）</div>
                    ${summaryHtml}
                </div>
            </div>
        `;
    } else if (type === "consolidate") {
        bodyHtml = `
            <div class="memory-change-col">
                <div class="memory-change-col-label">退场的正文</div>
                <div class="memory-change-text">${renderMemoryTextWithNoteRefs(original) || "-"}</div>
            </div>
        `;
    } else if (type === "reflux") {
        // 回流是机器把暖起来的退场行搬回常驻块，没有请求载荷；正文可能因老台账缺失，
        // 读数（占用字数 / 最近使用）始终在，缺正文时就靠它把这一笔说清。
        const rawChars = change?.rendered_chars;
        const renderedChars = rawChars === null || rawChars === undefined || rawChars === "" ? NaN : Number(rawChars);
        const touchedText = formatCompactTime(change?.last_touched_at) || String(change?.last_touched_at || "").trim();
        const facts = [];
        if (Number.isFinite(renderedChars)) facts.push(`占用 ${Math.max(Math.round(renderedChars), 0)} 字`);
        if (touchedText) facts.push(`最近使用 ${touchedText}`);
        bodyHtml = `
            <div class="memory-change-col">
                <div class="memory-change-col-label">回到常驻块</div>
                <div class="memory-change-text">${content.trim()
                    ? renderMemoryTextWithNoteRefs(content)
                    : esc(facts.length ? `退场记忆回到常驻块（${facts.join(" · ")}）` : "退场记忆回到常驻块。")}</div>
                ${content.trim() && facts.length ? `<div class="memory-change-col-label">回流读数</div>
                <div class="memory-change-text">${esc(facts.join(" · "))}</div>` : ""}
            </div>
        `;
    } else if (type === "category_purge") {
        const reasonHtml = deleteReason
            ? `<div class="memory-change-col-label">删除原因</div>
               <div class="memory-change-text">${renderMemoryTextWithNoteRefs(deleteReason)}</div>`
            : "";
        bodyHtml = `
            <div class="memory-change-col">
                ${reasonHtml}
                <div class="memory-change-col-label">从「${esc(String(change?.note_ref || "-"))}」摘下的正文</div>
                <div class="memory-change-text">${renderMemoryTextWithNoteRefs(original) || "-"}</div>
            </div>
        `;
    } else if (type === "note_reaped") {
        const reason = String(change?.reason || "").trim();
        bodyHtml = `
            <div class="memory-change-col">
                <div class="memory-change-col-label">回收原因</div>
                <div class="memory-change-text">${esc(MEMORY_NOTE_REAP_REASONS[reason] || reason || "-")}</div>
            </div>
        `;
    } else {
        bodyHtml = `
            <div class="memory-change-col">
                <div class="memory-change-col-label">新增内容</div>
                <div class="memory-change-text">${renderMemoryTextWithNoteRefs(content) || "-"}</div>
            </div>
        `;
    }

    const idChip = noteRef
        ? `<span class="policy-chip neutral">ref:${esc(noteRef)}</span>`
        : (memoryId ? `<span class="policy-chip neutral">${esc(memoryId)}</span>` : "");
    // 省 0 字是台账的合法读数（正文本来就等于摘要，标记只为给它开归并的门），
    // 不给读数，操作员就会把两列一致当成渲染坏了。
    const freed = Number(change?.freed_chars);
    const freedChip = type === "compress_for_capacity" && Number.isFinite(freed)
        ? `<span class="policy-chip neutral" title="这行改印摘要后腾出的常驻字数；省 0 字表示正文本来就等于摘要，标记只为让它将来可被归并退场">省 ${Math.max(freed, 0)} 字</span>`
        : "";

    return `
        <div class="memory-change-block" data-change-type="${esc(type)}">
            <div class="memory-change-head">
                <span class="memory-change-type">${esc(typeLabel)}</span>
                ${idChip}
                ${freedChip}
            </div>
            ${bodyHtml}
        </div>
    `;
}

function renderMemoryChangeList(changes) {
    const items = Array.isArray(changes) ? changes : [];
    if (!items.length) return "";
    return `<div class="memory-change-list">${items.map((change) => renderMemoryChangeBlock(change)).join("")}</div>`;
}

function memoryPreviewText(text, maxChars = 240) {
    const value = String(text || "").trim();
    if (!value) return "";
    if (value.length <= maxChars) return value;
    return `${value.slice(0, maxChars).trimEnd()}…`;
}

function renderMemoryPreviewBlock(label, text) {
    const preview = memoryPreviewText(text);
    if (!preview) return "";
    return `
        <div class="memory-card-preview">
            <div class="memory-card-preview-label">${esc(label || "预览")}</div>
            <div class="memory-card-preview-text">${esc(preview)}</div>
        </div>
    `;
}

function ensureMemoryNotePreviewUi() {
    if (U.memoryNoteBackdrop && U.memoryNoteDrawer) return;
    const host = U.viewMemory || document.body;
    const backdrop = document.createElement("div");
    backdrop.id = "memory-note-preview-backdrop";
    backdrop.className = "detail-backdrop";
    backdrop.setAttribute("aria-hidden", "true");
    const drawer = document.createElement("section");
    drawer.id = "memory-note-preview-drawer";
    drawer.className = "panel detail-drawer memory-note-preview-drawer";
    drawer.setAttribute("role", "dialog");
    drawer.setAttribute("aria-modal", "true");
    drawer.setAttribute("aria-hidden", "true");
    drawer.setAttribute("aria-labelledby", "memory-note-preview-title");
    drawer.tabIndex = -1;
    drawer.innerHTML = `
        <div class="detail-modal-header">
            <div class="memory-note-preview-head">
                <h2 id="memory-note-preview-title">Note 预览</h2>
                <p id="memory-note-preview-subtitle" class="subtitle"></p>
            </div>
            <div class="memory-note-head-actions">
                <button type="button" class="toolbar-btn ghost" data-memory-note-edit-toggle title="进入编辑模式修改 note 正文">编辑</button>
                <button type="button" class="toolbar-btn ghost" data-memory-note-close data-modal-close>关闭</button>
            </div>
        </div>
        <div class="detail-modal-body">
            <nav id="memory-note-preview-trail" class="memory-note-preview-trail" hidden aria-label="归并记忆浏览路径"></nav>
            <div class="memory-note-preview-shell">
                <div id="memory-note-preview-status" class="memory-note-preview-status"></div>
            <!-- note 正文按 Markdown 渲染：容器用 div，pre 会把排版元素间的空白原样留出来。 -->
            <div id="memory-note-preview-body" class="memory-note-preview-body markdown-content"></div>
                <textarea id="memory-note-edit-body" class="memory-note-edit-body" rows="12" hidden aria-label="note 正文编辑"></textarea>
            </div>
        </div>
        <div id="memory-note-edit-footer" class="detail-modal-footer memory-note-edit-footer" hidden>
            <div class="memory-note-edit-buttons">
                <button type="button" class="toolbar-btn ghost" data-memory-note-edit-cancel>取消</button>
                <button type="button" class="toolbar-btn success" data-memory-note-edit-save>保存修改</button>
            </div>
        </div>
    `;
    host.appendChild(backdrop);
    host.appendChild(drawer);
    U.memoryNoteBackdrop = backdrop;
    U.memoryNoteDrawer = drawer;
    U.memoryNoteTitle = drawer.querySelector("#memory-note-preview-title");
    U.memoryNoteSubtitle = drawer.querySelector("#memory-note-preview-subtitle");
    U.memoryNoteStatus = drawer.querySelector("#memory-note-preview-status");
    U.memoryNoteBody = drawer.querySelector("#memory-note-preview-body");
    U.memoryNoteTrail = drawer.querySelector("#memory-note-preview-trail");
    U.memoryNoteEditBody = drawer.querySelector("#memory-note-edit-body");
    U.memoryNoteEditFooter = drawer.querySelector("#memory-note-edit-footer");
    U.memoryNoteEditToggle = drawer.querySelector("[data-memory-note-edit-toggle]");
    U.memoryNoteEditSave = drawer.querySelector("[data-memory-note-edit-save]");
    U.memoryNoteClose = drawer.querySelector("[data-memory-note-close]");
    U.memoryNoteClose?.addEventListener("click", () => closeMemoryNotePreview());
    U.memoryNoteBackdrop?.addEventListener("click", () => closeMemoryNotePreview());
    U.memoryNoteEditToggle?.addEventListener("click", () => toggleMemoryNoteEditMode());
    drawer.querySelector("[data-memory-note-edit-cancel]")?.addEventListener("click", () => {
        S.memoryNotePreview.editMode = false;
        renderMemoryNotePreview();
    });
    U.memoryNoteEditSave?.addEventListener("click", () => requestMemoryNoteSave());
    U.memoryNoteEditBody?.addEventListener("input", () => {
        S.memoryNotePreview.editBody = U.memoryNoteEditBody.value || "";
    });
    // 归并记忆浏览的列表行、面包屑与正文里的 note 令牌都在这个窗内走完：借其它显示面
    // 的委托会让一次点击开出两个窗，两级内容还各说各话。
    drawer.addEventListener("click", (e) => {
        const preview = S.memoryNotePreview;
        // 这一层是浏览道：分类 note 的写侧只有归并 agent，note 更新端点对 memory/index/
        // 回 404，所以这里的开关一律不给编辑——留着就是点了必失败的假门。
        const readOnly = { editable: false, origin: "index" };
        const crumb = e.target.closest("[data-memory-note-trail-ref]");
        if (crumb) {
            const crumbRef = String(crumb.dataset.memoryNoteTrailRef || "").trim();
            if (!crumbRef) return;
            const trail = Array.isArray(preview.trail) ? preview.trail : [];
            const cut = trail.findIndex((entry) => String(entry?.ref || "").trim() === crumbRef);
            void openMemoryNotePreview(crumbRef, { ...readOnly, trail: cut > 0 ? trail.slice(0, cut) : [] });
            return;
        }
        const noteTrigger = e.target.closest("[data-memory-note-ref]");
        if (!noteTrigger) return;
        const noteRef = String(noteTrigger.dataset.memoryNoteRef || "").trim();
        if (!noteRef) return;
        const trail = Array.isArray(preview.trail) ? [...preview.trail] : [];
        if (preview.mode === "note" && preview.ref && preview.ref !== noteRef) {
            trail.push({ ref: preview.ref });
        }
        void openMemoryNotePreview(noteRef, { ...readOnly, trail });
    });
}

function renderMemoryNotePreview() {
    ensureMemoryNotePreviewUi();
    const preview = S.memoryNotePreview;
    const noteRef = String(preview.ref || "").trim();
    // 同一个窗两种形态：index=归并区分类列表，note=某份 note 正文（含一路点下去的层级）。
    const isIndex = String(preview.mode || "note") === "index";
    const editable = !!preview.editable && !isIndex;
    const editMode = !!preview.editMode && editable;
    if (U.memoryNoteTitle) {
        U.memoryNoteTitle.textContent = isIndex
            ? "归并记忆"
            : (noteRef ? `Note 预览 · ${noteRef}` : "Note 预览");
    }
    if (U.memoryNoteSubtitle) {
        U.memoryNoteSubtitle.textContent = isIndex ? "归并区每分类一行，点分类名看正文。" : "";
    }
    if (U.memoryNoteTrail) {
        const trailHtml = isIndex ? "" : renderMemoryNoteTrailHtml(preview);
        setInnerHtmlPreservingScroll(U.memoryNoteTrail, trailHtml);
        U.memoryNoteTrail.hidden = !trailHtml;
    }
    if (U.memoryNoteStatus) {
        const errorText = String(isIndex ? (preview.indexError || "") : (preview.error || "")).trim();
        const busy = isIndex ? !!preview.indexBusy : !!preview.busy;
        if (busy) {
            U.memoryNoteStatus.textContent = isIndex ? "正在加载归并记忆..." : "正在加载 note 正文...";
            U.memoryNoteStatus.hidden = false;
            U.memoryNoteStatus.classList.remove("is-error");
        } else if (errorText) {
            U.memoryNoteStatus.textContent = errorText;
            U.memoryNoteStatus.hidden = false;
            U.memoryNoteStatus.classList.add("is-error");
        } else {
            U.memoryNoteStatus.textContent = isIndex ? "" : (noteRef ? `当前预览：${noteRef}` : "");
            U.memoryNoteStatus.hidden = isIndex ? true : !noteRef;
            U.memoryNoteStatus.classList.remove("is-error");
        }
    }
    if (U.memoryNoteBody) {
        U.memoryNoteBody.hidden = isIndex || editMode;
        if (!isIndex && !editMode) {
            const bodyText = String(preview.body || "");
            // 只读预览按 Markdown 排版；编辑态仍用 textarea 原文，两者互不影响。
            setInnerHtmlPreservingScroll(
                U.memoryNoteBody,
                preview.busy ? "" : renderMemoryNoteBodyHtml(bodyText),
            );
        }
    }
    if (U.memoryNoteEditBody) {
        U.memoryNoteEditBody.hidden = !editMode;
        if (editMode && document.activeElement !== U.memoryNoteEditBody) {
            U.memoryNoteEditBody.value = String(S.memoryNotePreview.editBody || "");
        }
    }
    if (U.memoryNoteEditFooter) U.memoryNoteEditFooter.hidden = !editMode;
    if (U.memoryNoteEditToggle) {
        U.memoryNoteEditToggle.hidden = !editable;
        U.memoryNoteEditToggle.textContent = editMode ? "完成" : "编辑";
        U.memoryNoteEditToggle.disabled = !!S.memoryNotePreview.busy || !!S.memoryNotePreview.saving;
    }
    if (U.memoryNoteEditSave) U.memoryNoteEditSave.disabled = !!S.memoryNotePreview.saving;
    setDrawerOpen(U.memoryNoteBackdrop, U.memoryNoteDrawer, !!S.memoryNotePreview.open);
}

function renderMemoryNoteTrailHtml(preview) {
    // 面包屑只在 note 之间一路点下去的那条道上出现；从记忆行/队列点开的预览仍是一层窗一句标题。
    if (String(preview.origin || "direct") !== "index") return "";
    const crumbs = [];
    (Array.isArray(preview.trail) ? preview.trail : []).forEach((entry) => {
        const ref = String(entry?.ref || "").trim();
        if (ref) crumbs.push({ label: ref, ref });
    });
    const currentRef = String(preview.ref || "").trim();
    if (currentRef) crumbs.push({ label: currentRef, current: true });
    if (crumbs.length <= 1) return "";
    return crumbs.map((crumb) => {
        if (crumb.current) {
            return `<span class="memory-note-trail-crumb is-current">${esc(crumb.label)}</span>`;
        }
        return `<button type="button" class="memory-note-trail-crumb" data-memory-note-trail-ref="${esc(crumb.ref)}">${esc(crumb.label)}</button>`;
    }).join(`<span class="memory-note-trail-sep">/</span>`);
}

function toggleMemoryNoteEditMode() {
    const preview = S.memoryNotePreview;
    if (preview.busy || preview.saving || !preview.editable) return;
    preview.editMode = !preview.editMode;
    if (preview.editMode) {
        preview.editBody = String(preview.body || "");
    }
    renderMemoryNotePreview();
    if (preview.editMode) U.memoryNoteEditBody?.focus();
}

function requestMemoryNoteSave() {
    const preview = S.memoryNotePreview;
    const ref = String(preview.ref || "").trim();
    if (!ref || preview.saving || !preview.editMode || !preview.editable) return;
    const body = String(U.memoryNoteEditBody?.value ?? preview.editBody ?? "");
    if (!body.trim()) {
        showToast({ title: "内容不能为空", text: "note 正文为必填项。", kind: "warn" });
        return;
    }
    openConfirm({
        title: "保存 note 修改",
        text: `确定保存对 ${ref} 的修改吗？`,
        confirmLabel: "保存",
        confirmKind: "danger",
        onConfirm: () => void runMemoryNoteSave(ref, body),
    });
}

function closeMemoryNotePreview() {
    S.memoryNotePreview.open = false;
    S.memoryNotePreview.editMode = false;
    S.memoryNotePreview.editBody = "";
    renderMemoryNotePreview();
}

async function openMemoryNotePreview(noteRef, options = {}) {
    const normalizedRef = String(noteRef || "").trim();
    if (!normalizedRef) return;
    ensureMemoryNotePreviewUi();
    S.memoryNotePreview.open = true;
    S.memoryNotePreview.busy = true;
    S.memoryNotePreview.ref = normalizedRef;
    S.memoryNotePreview.body = "";
    S.memoryNotePreview.error = "";
    S.memoryNotePreview.editMode = false;
    S.memoryNotePreview.editBody = "";
    // 已处理批次的历史入口（变更内容等）打开的 note 窗只读，不提供编辑
    S.memoryNotePreview.editable = options.editable !== false;
    S.memoryNotePreview.mode = "note";
    // 从「归并记忆」浏览层点进来的带路径，面包屑才能一路回退；其它入口保持单层窗。
    S.memoryNotePreview.origin = String(options.origin || "direct");
    S.memoryNotePreview.trail = Array.isArray(options.trail) ? options.trail : [];
    S.memoryNotePreview.requestToken += 1;
    const requestToken = S.memoryNotePreview.requestToken;
    renderMemoryNotePreview();
    try {
        const item = await ApiClient.getMemoryNote(noteRef, "", memoryBrowserDomainQuery());
        if (requestToken !== S.memoryNotePreview.requestToken) return;
        S.memoryNotePreview.ref = String(item?.ref || normalizedRef).trim() || normalizedRef;
        S.memoryNotePreview.body = String(item?.body || "");
        S.memoryNotePreview.error = "";
    } catch (error) {
        if (requestToken !== S.memoryNotePreview.requestToken) return;
        S.memoryNotePreview.error = error?.message || "读取记忆 note 失败";
        showToast({ title: "Note 预览失败", text: S.memoryNotePreview.error, kind: "error" });
    } finally {
        if (requestToken !== S.memoryNotePreview.requestToken) return;
        S.memoryNotePreview.busy = false;
        renderMemoryNotePreview();
    }
}

// 跳转到来源：会话走 CEO 会话激活（找不到由 activateCeoSession 自己提示），
// 节点先打开对应任务树再定位；目标已删除时给一条明确提示。
async function jumpToMemorySource(source) {
    const kind = String(source?.kind || "").trim();
    const id = String(source?.id || "").trim();
    if (!id) return;
    if (kind === "session") {
        if (typeof jumpToCeoSession === "function") jumpToCeoSession(id);
        return;
    }
    if (kind !== "node") return;
    const taskId = String(source?.taskId || "").trim();
    const findNode = typeof findTreeNode === "function" ? findTreeNode : null;
    const loadTask = typeof loadTaskDetail === "function" ? loadTaskDetail : null;
    let node = findNode ? findNode(S.treeView, id) : null;
    if (!node && taskId && loadTask) {
        try {
            await loadTask(taskId);
        } catch (error) {
            void error;
            showToast({ title: "来源已删除", text: `任务 ${taskId} 已不存在，无法打开节点 ${id}。`, kind: "warn" });
            return;
        }
        node = findNode ? findNode(S.treeView, id) : null;
    }
    if (!node) {
        showToast({ title: "来源已删除", text: `节点 ${id} 已不在任务树中。`, kind: "warn" });
        return;
    }
    if (typeof jumpToTaskNodeDetail === "function") jumpToTaskNodeDetail(id);
}

function ensureMemoryDetailPreviewUi() {
    if (U.memoryDetailBackdrop && U.memoryDetailDrawer) return;
    const host = U.viewMemory || document.body;
    const backdrop = document.createElement("div");
    backdrop.id = "memory-detail-preview-backdrop";
    backdrop.className = "detail-backdrop";
    backdrop.setAttribute("aria-hidden", "true");
    const drawer = document.createElement("section");
    drawer.id = "memory-detail-preview-drawer";
    drawer.className = "panel detail-drawer memory-detail-preview-drawer";
    drawer.setAttribute("role", "dialog");
    drawer.setAttribute("aria-modal", "true");
    drawer.setAttribute("aria-hidden", "true");
    drawer.setAttribute("aria-labelledby", "memory-detail-preview-title");
    drawer.tabIndex = -1;
    drawer.innerHTML = `
        <div class="detail-modal-header">
            <div class="memory-detail-preview-head">
                <div class="memory-detail-preview-title-row">
                    <h2 id="memory-detail-preview-title">只读记忆详情</h2>
                    <span id="memory-detail-preview-domain" class="memory-detail-domain-chip" hidden></span>
                </div>
                <p id="memory-detail-preview-subtitle" class="subtitle">完整内容仅供查看，不支持编辑或保存。</p>
            </div>
            <button type="button" class="toolbar-btn ghost" data-memory-detail-close data-modal-close>关闭</button>
        </div>
        <div class="detail-modal-body">
            <div class="memory-detail-preview-shell">
                <div id="memory-detail-preview-meta" class="memory-detail-preview-groups"></div>
                <section id="memory-detail-preview-primary-section" class="memory-detail-preview-text-section">
                    <div id="memory-detail-preview-primary-title" class="memory-detail-preview-text-title">正文内容</div>
                    <div id="memory-detail-preview-primary" class="memory-detail-preview-text-block memory-card-body-text-rich"></div>
                </section>
                <section id="memory-detail-preview-secondary-section" class="memory-detail-preview-text-section" hidden>
                    <div id="memory-detail-preview-secondary-title" class="memory-detail-preview-text-title">补充信息</div>
                    <div id="memory-detail-preview-secondary" class="memory-detail-preview-text-block memory-card-body-text-rich"></div>
                </section>
            </div>
        </div>
        <div id="memory-detail-preview-actions" class="detail-modal-footer memory-detail-preview-actions" hidden>
            <span id="memory-detail-preview-actions-hint" class="memory-detail-actions-hint"></span>
            <div class="memory-detail-actions-buttons">
                <button type="button" class="toolbar-btn danger" data-memory-failed-action="discard">放弃</button>
                <button type="button" class="toolbar-btn success" data-memory-failed-action="retry">
                    <i data-lucide="rotate-ccw" aria-hidden="true"></i>
                    重试（重新入队尾）
                </button>
            </div>
        </div>
    `;
    host.appendChild(backdrop);
    host.appendChild(drawer);
    U.memoryDetailBackdrop = backdrop;
    U.memoryDetailDrawer = drawer;
    U.memoryDetailTitle = drawer.querySelector("#memory-detail-preview-title");
    U.memoryDetailDomain = drawer.querySelector("#memory-detail-preview-domain");
    U.memoryDetailSubtitle = drawer.querySelector("#memory-detail-preview-subtitle");
    U.memoryDetailMeta = drawer.querySelector("#memory-detail-preview-meta");
    U.memoryDetailPrimarySection = drawer.querySelector("#memory-detail-preview-primary-section");
    U.memoryDetailPrimaryTitle = drawer.querySelector("#memory-detail-preview-primary-title");
    U.memoryDetailPrimary = drawer.querySelector("#memory-detail-preview-primary");
    U.memoryDetailSecondarySection = drawer.querySelector("#memory-detail-preview-secondary-section");
    U.memoryDetailSecondaryTitle = drawer.querySelector("#memory-detail-preview-secondary-title");
    U.memoryDetailSecondary = drawer.querySelector("#memory-detail-preview-secondary");
    U.memoryDetailActions = drawer.querySelector("#memory-detail-preview-actions");
    U.memoryDetailActionsHint = drawer.querySelector("#memory-detail-preview-actions-hint");
    U.memoryDetailClose = drawer.querySelector("[data-memory-detail-close]");
    U.memoryDetailClose?.addEventListener("click", () => closeMemoryDetailPreview());
    U.memoryDetailBackdrop?.addEventListener("click", () => closeMemoryDetailPreview());
    U.memoryDetailDrawer?.addEventListener("click", (e) => {
        if (!(e.target instanceof Element)) return;
        const payloadMore = e.target.closest("[data-memory-payload-more]");
        if (payloadMore) {
            e.preventDefault();
            e.stopPropagation();
            if (payloadMore.disabled) return;
            void loadMoreMemoryPayloadBlock(payloadMore);
            return;
        }
        const sourceJump = e.target.closest("[data-memory-source-jump]");
        if (sourceJump) {
            e.preventDefault();
            e.stopPropagation();
            closeMemoryDetailPreview();
            void jumpToMemorySource({
                kind: sourceJump.dataset.memorySourceJump || "",
                id: sourceJump.dataset.memorySourceId || "",
                taskId: sourceJump.dataset.memorySourceTask || "",
            });
            return;
        }
        const failedAction = e.target.closest("[data-memory-failed-action]");
        if (failedAction) {
            e.preventDefault();
            e.stopPropagation();
            if (failedAction.disabled) return;
            const failedId = String(S.memoryDetailPreview?.key || "").trim();
            const action = String(failedAction.dataset?.memoryFailedAction || "").trim();
            if (!failedId || !action) return;
            if (action === "discard") {
                requestMemoryFailedDiscard(failedId);
            } else {
                void runMemoryFailedAction("retry", failedId);
            }
            return;
        }
        const noteTrigger = e.target.closest("[data-memory-note-ref]");
        if (!noteTrigger) return;
        e.preventDefault();
        e.stopPropagation();
        // 已处理批次详情（含变更内容）是历史视图：其 note 窗只读，不提供编辑
        const readOnlyNote = String(S.memoryDetailPreview?.kind || "").trim() === "processed";
        void openMemoryNotePreview(noteTrigger.dataset.memoryNoteRef || "", { editable: !readOnlyNote });
    });
}

function renderMemoryDetailPreview() {
    ensureMemoryDetailPreviewUi();
    const preview = S.memoryDetailPreview || {};
    if (U.memoryDetailTitle) U.memoryDetailTitle.textContent = String(preview.title || "").trim() || "只读记忆详情";
    if (U.memoryDetailSubtitle) U.memoryDetailSubtitle.textContent = String(preview.subtitle || "").trim() || "完整内容仅供查看，不支持编辑或保存。";
    if (U.memoryDetailDomain) {
        const domainText = String(preview.domainText || "").trim();
        U.memoryDetailDomain.textContent = domainText;
        U.memoryDetailDomain.dataset.memoryDomain = domainText === "全局" ? "global" : "private";
        U.memoryDetailDomain.hidden = !domainText;
    }
    if (U.memoryDetailMeta) {
        const explicitGroups = Array.isArray(preview.groups) ? preview.groups : [];
        const fallbackFields = Array.isArray(preview.fields) ? preview.fields : [];
        const normalizedGroups = explicitGroups.length
            ? explicitGroups
            : (preview.kind === "processed"
                ? [
                    { title: "基础信息", items: fallbackFields },
                ]
                : [
                    { title: "基础信息", items: fallbackFields.slice(0, 4) },
                    { title: "运行信息", items: fallbackFields.slice(4) },
                ]);
        U.memoryDetailMeta.innerHTML = normalizedGroups.map((group) => {
            const items = Array.isArray(group?.items) ? group.items : [];
            return `
                <section class="memory-detail-preview-group">
                    <div class="memory-detail-preview-group-head">
                        <div class="memory-detail-preview-group-title">${esc(String(group?.title || "").trim() || "-")}</div>
                    </div>
                    <div class="memory-detail-preview-group-body">
                        ${items.map((item) => `
                            <div class="memory-detail-preview-field">
                                <div class="memory-detail-preview-field-label">${esc(String(item?.label || "").trim() || "-")}</div>
                                <div class="memory-detail-preview-field-value">${renderMemoryDetailFieldValue(item)}</div>
                            </div>
                        `).join("")}
                    </div>
                </section>
            `;
        }).join("");
    }
    const dreamStructured = Boolean(preview.isDream && preview.dreamScope);
    const dreamFull = dreamStructured && memoryDreamIsFullScope(preview.dreamScope);
    const primaryBlocks = Array.isArray(preview.primaryBlocks) ? preview.primaryBlocks : [];
    const primaryText = String(preview.primaryText || "").trim();
    // 机器结算（回流）没有请求载荷：整块「原始请求内容」藏起来，只留变更内容。
    const hidePrimary = preview.kind === "processed" && !dreamStructured && !primaryBlocks.length && !primaryText;
    if (U.memoryDetailPrimarySection) U.memoryDetailPrimarySection.hidden = hidePrimary;
    if (U.memoryDetailPrimaryTitle) {
        U.memoryDetailPrimaryTitle.textContent = dreamFull
            ? "全量整理"
            : (dreamStructured
                ? "整理范围"
                : (preview.kind === "processed" ? "原始请求内容" : "请求正文"));
    }
    if (U.memoryDetailPrimary) {
        const blocks = primaryBlocks;
        if (dreamStructured) {
            // dream 行主区给可读的整理范围；原始 JSON 载荷折叠保留作取证，不删存储。
            const rawHtml = blocks.length
                ? renderMemoryPayloadBlocks(blocks, String(preview.kind || "").trim(), String(preview.key || "").trim())
                : "";
            const html = renderMemoryDreamScope(preview.dreamScope, preview.dreamTriggerLabel)
                + (rawHtml ? `<details class="memory-dream-raw"><summary>原始载荷（取证）</summary>${rawHtml}</details>` : "");
            setInnerHtmlPreservingScroll(U.memoryDetailPrimary, html);
        } else if (blocks.length) {
            setInnerHtmlPreservingScroll(
                U.memoryDetailPrimary,
                renderMemoryPayloadBlocks(blocks, String(preview.kind || "").trim(), String(preview.key || "").trim()),
            );
        } else {
            const fallbackText = primaryText || "当前没有可显示的正文。";
            setInnerHtmlPreservingScroll(U.memoryDetailPrimary, renderMemoryTextWithNoteRefs(fallbackText));
        }
    }
    const secondaryText = String(preview.secondaryText || "").trim();
    const changeListHtml = renderMemoryChangeList(preview.changes);
    const reconstructedHint = changeListHtml && preview.changesReconstructed
        ? `<div class="memory-change-reconstructed-hint">以下变更由历史摘要重建；当时的原文与删除内容未被保留。</div>`
        : "";
    const hasSecondary = Boolean(changeListHtml) || Boolean(secondaryText);
    if (U.memoryDetailSecondarySection) U.memoryDetailSecondarySection.hidden = !hasSecondary;
    if (U.memoryDetailSecondaryTitle) {
        U.memoryDetailSecondaryTitle.textContent = String(preview.secondaryTitle || "").trim()
            || (preview.kind === "processed" ? "变更内容" : "最近错误");
    }
    if (U.memoryDetailSecondary) {
        if (changeListHtml) {
            setInnerHtmlPreservingScroll(U.memoryDetailSecondary, reconstructedHint + changeListHtml);
        } else {
            setInnerHtmlPreservingScroll(U.memoryDetailSecondary, secondaryText ? renderMemoryTextWithNoteRefs(secondaryText) : "");
        }
    }
    const shell = U.memoryDetailDrawer?.querySelector(".memory-detail-preview-shell") || null;
    if (shell && U.memoryDetailSecondarySection && U.memoryDetailPrimarySection) {
        const wantsSecondaryFirst = preview.kind === "processed" || preview.kind === "failed";
        const secondaryFirstNow = U.memoryDetailSecondarySection.nextElementSibling === U.memoryDetailPrimarySection;
        // 仅在顺序确实需要改变时才移动节点：每次轮询都 insertBefore/appendChild
        // 会重建 DOM 子树，把变更内容滚动条重置回顶部。
        if (wantsSecondaryFirst && !secondaryFirstNow) {
            shell.insertBefore(U.memoryDetailSecondarySection, U.memoryDetailPrimarySection);
        } else if (!wantsSecondaryFirst && secondaryFirstNow) {
            shell.appendChild(U.memoryDetailSecondarySection);
        }
    }
    if (U.memoryDetailActions) {
        const isFailedOpen = !!preview.open && preview.kind === "failed";
        U.memoryDetailActions.hidden = !isFailedOpen;
        if (isFailedOpen) {
            const failedRecord = Array.isArray(S.memoryFailedItems)
                ? S.memoryFailedItems.find((item) => String(item?.failed_id || "").trim() === String(preview.key || "").trim())
                : null;
            const actionBusy = String(S.memoryFailedActionBusy || "").trim();
            if (U.memoryDetailActionsHint) {
                U.memoryDetailActionsHint.textContent = S.memoryFailedMutationsEnabled
                    ? (failedRecord ? memoryFailedAutoRetryHint(failedRecord) : "")
                    : "服务端未启用 G3KU_ENABLE_MEMORY_ADMIN_MUTATIONS，重试 / 放弃不可用";
            }
            U.memoryDetailActions.querySelectorAll("[data-memory-failed-action]").forEach((button) => {
                button.disabled = !S.memoryFailedMutationsEnabled || !!actionBusy || !failedRecord;
            });
        }
    }
    setDrawerOpen(U.memoryDetailBackdrop, U.memoryDetailDrawer, !!preview.open);
    icons();
}

function closeMemoryDetailPreview() {
    S.memoryDetailPreview.open = false;
    renderMemoryDetailPreview();
}

function memorySessionJumpable(sessionKey) {
    const key = String(sessionKey || "").trim();
    return key.startsWith("web:") || key.startsWith("ext:") || key.startsWith("china:");
}

// 行所属的记忆域：全局 / 私有。聚合读面每行自带，域标记挂在详情主标题旁。
function memoryRowDomainText(source) {
    const domain = String(source?.domain || source?.memory_domain || "").trim().toLowerCase();
    if (domain === "global") return "全局";
    if (domain === "private") return "私有";
    return "";
}

// 「来源」字段：节点道写入指回节点（带任务 id 才能打开任务树），会话写入指回会话；
// 内部调度（整理/归并等）没有可跳转目标，退回卡片同款来源文案。
function memorySourceField(kind, source) {
    const links = [];
    const seen = new Set();
    const pushLink = (linkKind, id, taskId = "") => {
        const rawId = String(id || "").trim();
        const dedupeKey = `${linkKind}:${rawId}`;
        if (!rawId || seen.has(dedupeKey)) return;
        seen.add(dedupeKey);
        links.push({ kind: linkKind, id: rawId, taskId: String(taskId || "").trim() });
    };
    if (kind === "processed") {
        const sessionKeys = Array.isArray(source?.session_keys) ? source.session_keys : [];
        const nodeIds = Array.isArray(source?.node_ids) ? source.node_ids : [];
        const taskIds = Array.isArray(source?.task_ids) ? source.task_ids : [];
        const count = Math.max(sessionKeys.length, nodeIds.length);
        for (let index = 0; index < count; index += 1) {
            const nodeId = String(nodeIds[index] || "").trim();
            if (nodeId) {
                pushLink("node", nodeId, taskIds[index]);
                continue;
            }
            const sessionKey = String(sessionKeys[index] || "").trim();
            if (memorySessionJumpable(sessionKey)) pushLink("session", sessionKey);
        }
        return {
            label: "来源",
            value: links.map((link) => link.id).join("、"),
            links,
        };
    }
    const nodeId = String(source?.node_id || "").trim();
    if (nodeId) pushLink("node", nodeId, source?.task_id);
    else if (memorySessionJumpable(source?.session_key)) pushLink("session", source?.session_key);
    const op = String(source?.op || "").trim().toLowerCase();
    const fallback = op === "dream" || op === "consolidate" ? "内部调度" : memoryQueueSourceLabel(source);
    return {
        label: "来源",
        value: links.length ? links.map((link) => link.id).join("、") : fallback,
        links,
    };
}

// 来源药丸与节点详情消息行同一版式（.task-node-ref + 短 id），完整 id 留在 title。
function renderMemoryDetailFieldValue(item) {
    const links = Array.isArray(item?.links) ? item.links.filter((link) => String(link?.id || "").trim()) : [];
    if (!links.length) {
        return esc(String(item?.value || "").trim() || "-");
    }
    return `<span class="memory-detail-preview-source-links">${links.map((link) => {
        const isNode = String(link.kind || "").trim() === "node";
        const id = String(link.id || "").trim();
        const title = isNode ? `打开节点 ${id}` : `打开会话 ${id}`;
        const displayId = isNode ? taskNodeDisplayId(id) : taskSessionDisplayId(id);
        return `<button type="button" class="task-node-ref" data-memory-source-jump="${isNode ? "node" : "session"}"
            data-memory-source-id="${esc(id)}" data-memory-source-task="${esc(String(link.taskId || "").trim())}"
            title="${esc(title)}"><i data-lucide="${isNode ? "circle-dot" : "arrow-up-right"}"></i><span class="task-node-ref-type">${isNode ? "节点" : "会话"}</span><span class="task-node-ref-id">${esc(displayId)}</span></button>`;
    }).join("")}</span>`;
}

function openMemoryDetailPreview(kind, key) {
    const normalizedKind = String(kind || "").trim();
    const normalizedKey = String(key || "").trim();
    if (!normalizedKind || !normalizedKey) return;
    const isProcessed = normalizedKind === "processed";
    const isFailed = normalizedKind === "failed";
    const source = isProcessed
        ? (Array.isArray(S.memoryProcessedItems) ? S.memoryProcessedItems.find((item) => String(item?.batch_id || "").trim() === normalizedKey) : null)
        : isFailed
            ? (Array.isArray(S.memoryFailedItems) ? S.memoryFailedItems.find((item) => String(item?.failed_id || "").trim() === normalizedKey) : null)
            : (Array.isArray(S.memoryQueueItems) ? S.memoryQueueItems.find((item) => String(item?.request_id || "").trim() === normalizedKey) : null);
    if (!source) return;
    const usage = source?.usage && typeof source.usage === "object" ? source.usage : {};
    const payloadTexts = Array.isArray(source?.payload_texts) ? source.payload_texts : [];
    const noopReason = isProcessed ? memoryProcessedNoopReason(source) : "";
    const isDream = memoryIsDreamItem(source);
    const dreamScope = isDream ? memoryDreamScopeOf(source) : null;
    const dreamTriggerLabel = isDream ? memoryDreamTriggerLabel(source) : "";
    const failedUsage = isFailed && source?.usage_total && typeof source.usage_total === "object" ? source.usage_total : {};
    const fields = isProcessed
        ? [
            memorySourceField("processed", source),
            { label: "状态", value: memoryProcessedStatusLabel(source) || "-" },
            { label: "操作", value: memoryProcessedOpLabel(source) || "-" },
            { label: "处理时长", value: memoryProcessedDurationText(source) },
            { label: "模型链", value: memoryAttemptedChainText(source) },
            { label: "请求数", value: memoryUsageCountedRequestText(source) },
            ...(memoryMergedRequestCount(source)
                ? [{ label: "合并条数", value: `${memoryMergedRequestCount(source)} 条队列请求` }]
                : []),
            { label: "输入", value: String(usage.input_tokens || 0) },
            { label: "输出", value: String(usage.output_tokens || 0) },
        ]
        : isFailed
            ? [
                { label: "记录", value: normalizedKey },
                { label: "失败类别", value: memoryFailedCategoryLabel(source) },
                { label: "操作", value: memoryOpLabel(source?.op) },
                { label: "请求数", value: memoryUsageCountedRequestText(source) },
                { label: "首次停车", value: formatCompactTime(source?.first_parked_at) || String(source?.first_parked_at || "-") },
                { label: "最近停车", value: formatCompactTime(source?.parked_at) || String(source?.parked_at || "-") },
                { label: "停车次数", value: String(source?.park_count || 0) },
                { label: "自动重排", value: String(source?.auto_requeue_count || 0) },
                { label: "手动重试", value: String(source?.manual_retry_count || 0) },
                { label: "累计输入", value: String(failedUsage.input_tokens || 0) },
                { label: "累计输出", value: String(failedUsage.output_tokens || 0) },
                { label: "重试策略", value: memoryFailedAutoRetryHint(source) },
            ]
            : [
                memorySourceField("queue", source),
                { label: "状态", value: memoryStatusLabel(source?.status) || "-" },
                { label: "入队时间", value: formatCompactTime(source?.created_at) || String(source?.created_at || "-") },
                { label: "开始处理", value: formatCompactTime(source?.processing_started_at) || String(source?.processing_started_at || "-") },
                { label: "决策源", value: String(source?.decision_source || "").trim() || "-" },
                { label: "触发来源", value: String(source?.trigger_source || "").trim() || "-" },
                { label: "下次重试", value: formatCompactTime(source?.retry_after) || String(source?.retry_after || "-") },
            ];
    S.memoryDetailPreview = {
        open: true,
        kind: normalizedKind,
        key: normalizedKey,
        title: isFailed ? "失败记忆详情" : "只读记忆详情",
        groups: isFailed
            ? [
                { title: "基础信息", items: fields.slice(0, 4) },
                { title: "停车与重试", items: fields.slice(4, 9) },
                { title: "累计成本与策略", items: fields.slice(9) },
            ]
            : [],
        subtitle: isProcessed
            ? `已处理批次 ${normalizedKey}`
            : isFailed
                ? `失败停车批次 ${normalizedKey}`
                : `队列请求 ${normalizedKey}`,
        domainText: memoryRowDomainText(source),
        fields,
        // 三面正文都按条给块（每块自带 request id、已显示区间与取全文按钮），
        // 正文只投服务端给的首屏，其余留在存储里原样不动。
        primaryBlocks: memoryPayloadBlocksFromRecord(source, normalizedKind),
        isDream,
        dreamScope,
        dreamTriggerLabel,
        primaryText: isProcessed
            ? payloadTexts.join("\n\n---\n\n")
            : String(source?.payload_text || ""),
        secondaryTitle: isProcessed
            ? (noopReason ? "无变更原因" : "变更内容")
            : isFailed
                ? "错误历史"
                : "最近错误",
        secondaryText: isProcessed
            ? String(noopReason || memoryProcessedChangePreview(source) || "")
            : isFailed
                ? memoryFailedErrorHistoryText(source)
                : String(source?.last_error_text || ""),
        changes: isProcessed ? memoryProcessedStructuredChanges(source) : [],
        changesReconstructed: isProcessed ? Boolean(source?.changes_reconstructed) : false,
    };
    renderMemoryDetailPreview();
}

function ensureMemoryBrowserUi() {
    if (U.memoryBrowserBackdrop && U.memoryBrowserDrawer) return;
    const host = U.viewMemory || document.body;
    const backdrop = document.createElement("div");
    backdrop.id = "memory-browser-backdrop";
    backdrop.className = "detail-backdrop";
    backdrop.setAttribute("aria-hidden", "true");
    const drawer = document.createElement("section");
    drawer.id = "memory-browser-drawer";
    drawer.className = "panel detail-drawer memory-browser-drawer";
    drawer.setAttribute("role", "dialog");
    drawer.setAttribute("aria-modal", "true");
    drawer.setAttribute("aria-hidden", "true");
    drawer.setAttribute("aria-labelledby", "memory-browser-title");
    drawer.tabIndex = -1;
    drawer.innerHTML = `
        <div class="detail-modal-header">
            <div class="memory-browser-head">
                <h2 id="memory-browser-title">当前记忆</h2>
                <p id="memory-browser-subtitle" class="subtitle">只列仍在上下文里的记忆；已退场的记忆不再列在这里，按关键词检索召回。</p>
            </div>
            <div class="memory-browser-head-actions">
                <button type="button" class="toolbar-btn ghost" id="memory-browser-edit-toggle" title="进入编辑模式：批量选择、修改与删除记忆">编辑</button>
                <button type="button" class="toolbar-btn ghost" data-memory-browser-close data-modal-close>关闭</button>
            </div>
        </div>
        <div class="detail-modal-body">
            <div class="memory-browser-domain-bar" id="memory-browser-domain-bar">
                <div class="memory-domain-toggle" role="tablist" aria-label="记忆范围">
                    <button type="button" class="toolbar-btn ghost" data-memory-domain-mode="global" role="tab">全局记忆</button>
                    <button type="button" class="toolbar-btn ghost" data-memory-domain-mode="private" role="tab">私有记忆</button>
                </div>
                <button type="button" class="toolbar-btn ghost" id="memory-browser-domain-pick" hidden>选择会话</button>
                <span id="memory-browser-domain-label" class="memory-browser-domain-label"></span>
                <span class="memory-browser-domain-spacer"></span>
                <button type="button" class="toolbar-btn ghost" id="memory-browser-retired">归并记忆</button>
                <button type="button" class="toolbar-btn ghost" id="memory-browser-dream">整理记忆</button>
            </div>
            <div class="memory-browser-toolbar">
                <input id="memory-browser-search" class="resource-search memory-browser-search-input" type="search" placeholder="搜索关键词（内容 / ID / 来源）" aria-label="搜索当前记忆" />
            </div>
            <div id="memory-browser-bulk-bar" class="memory-browser-bulk-bar" hidden>
                <label class="memory-browser-select-all">
                    <input type="checkbox" class="ui-checkbox-input" id="memory-browser-select-all" aria-label="全选当前筛选结果" />
                    <span class="ui-checkbox-box" aria-hidden="true"></span>
                    <span>全选</span>
                </label>
                <span id="memory-browser-selected-count" class="memory-browser-selected-count">已选 0 条</span>
                <button type="button" id="memory-browser-bulk-delete" class="toolbar-btn danger memory-browser-bulk-delete" disabled>
                    <i data-lucide="trash-2" aria-hidden="true"></i>
                    删除选中
                </button>
            </div>
            <div class="memory-browser-table-wrap">
                <table class="memory-browser-table">
                    <thead>
                        <tr>
                            <th id="memory-browser-th-select" class="memory-browser-col-select" hidden></th>
                            <th class="sortable" data-memory-sort="created_at" tabindex="0" role="button">创建时间<span class="sort-ind" data-sort-ind="created_at"></span></th>
                            <th class="sortable" data-memory-sort="refresh_count" tabindex="0" role="button">刷新值<span class="sort-ind" data-sort-ind="refresh_count"></span></th>
                            <th class="sortable" data-memory-sort="passed_count" tabindex="0" role="button">通过次数<span class="sort-ind" data-sort-ind="passed_count"></span></th>
                            <th>来源</th>
                            <th>ID</th>
                            <th>记忆内容</th>
                            <th id="memory-browser-th-actions" class="memory-browser-col-actions" hidden>操作</th>
                        </tr>
                    </thead>
                    <tbody id="memory-browser-tbody"></tbody>
                </table>
            </div>
            <div id="memory-browser-status" class="resource-page-indicator" aria-live="polite"></div>
        </div>
        <div id="memory-browser-edit-backdrop" class="memory-browser-edit-backdrop" hidden aria-hidden="true"></div>
        <section id="memory-browser-edit-dialog" class="panel memory-browser-edit-dialog" role="dialog" aria-modal="true" aria-hidden="true" aria-labelledby="memory-browser-edit-title" tabindex="-1" hidden>
            <div class="detail-modal-header">
                <div class="memory-browser-head">
                    <h2 id="memory-browser-edit-title">编辑记忆</h2>
                    <p id="memory-browser-edit-subtitle" class="subtitle">保存前会再次确认；修改会同步重建 MEMORY.md 镜像。</p>
                </div>
                <button type="button" class="toolbar-btn ghost" data-memory-browser-edit-close>取消</button>
            </div>
            <div class="detail-modal-body memory-browser-edit-body">
                <label class="memory-browser-edit-field" for="memory-browser-edit-memory-id">
                    <span>记忆 ID</span>
                    <input id="memory-browser-edit-memory-id" type="text" readonly />
                </label>
                <label class="memory-browser-edit-field" for="memory-browser-edit-body">
                    <span>记忆内容</span>
                    <textarea id="memory-browser-edit-body" rows="6" placeholder="记忆正文（必填）"></textarea>
                </label>
                <label class="memory-browser-edit-field" for="memory-browser-edit-minimal">
                    <span>最小记忆（minimal_memory，留空即清空）</span>
                    <input id="memory-browser-edit-minimal" type="text" placeholder="条件->要求关键词" />
                </label>
            </div>
            <div class="detail-modal-footer memory-browser-edit-footer">
                <button type="button" class="toolbar-btn ghost" data-memory-browser-edit-cancel>取消</button>
                <button type="button" class="toolbar-btn success" data-memory-browser-edit-save>保存修改</button>
            </div>
        </section>
        <div id="memory-delete-backdrop" class="memory-browser-edit-backdrop" hidden aria-hidden="true"></div>
        <section id="memory-delete-dialog" class="panel memory-browser-edit-dialog memory-delete-dialog" role="dialog" aria-modal="true" aria-hidden="true" aria-labelledby="memory-delete-title" tabindex="-1" hidden>
            <div class="detail-modal-header">
                <div class="memory-browser-head">
                    <h2 id="memory-delete-title">删除记忆</h2>
                    <p id="memory-delete-subtitle" class="subtitle">删除后 MEMORY.md 镜像会同步重建，操作不可撤销。</p>
                </div>
                <button type="button" class="toolbar-btn ghost" data-memory-delete-close>取消</button>
            </div>
            <div class="detail-modal-body memory-delete-body">
                <p class="memory-delete-hint">笔记不在这里删除：被删记忆独占的笔记会在提交后由所有权回收自动清理，仍被其他记忆持有的保持原样。</p>
                <div id="memory-delete-notes" class="memory-delete-notes"></div>
            </div>
            <div class="detail-modal-footer memory-browser-edit-footer">
                <button type="button" class="toolbar-btn ghost" data-memory-delete-cancel>取消</button>
                <button type="button" class="toolbar-btn danger" data-memory-delete-confirm>
                    <i data-lucide="trash-2" aria-hidden="true"></i>
                    删除
                </button>
            </div>
        </section>
    `;
    host.appendChild(backdrop);
    host.appendChild(drawer);
    U.memoryBrowserBackdrop = backdrop;
    U.memoryBrowserDrawer = drawer;
    U.memoryBrowserDomainBar = drawer.querySelector("#memory-browser-domain-bar");
    U.memoryBrowserDomainPick = drawer.querySelector("#memory-browser-domain-pick");
    U.memoryBrowserDomainLabel = drawer.querySelector("#memory-browser-domain-label");
    U.memoryBrowserRetired = drawer.querySelector("#memory-browser-retired");
    U.memoryBrowserDream = drawer.querySelector("#memory-browser-dream");
    U.memoryBrowserTitle = drawer.querySelector("#memory-browser-title");
    U.memoryBrowserSubtitle = drawer.querySelector("#memory-browser-subtitle");
    U.memoryBrowserSearch = drawer.querySelector("#memory-browser-search");
    U.memoryBrowserTbody = drawer.querySelector("#memory-browser-tbody");
    U.memoryBrowserStatus = drawer.querySelector("#memory-browser-status");
    U.memoryBrowserClose = drawer.querySelector("[data-memory-browser-close]");
    U.memoryBrowserEditToggle = drawer.querySelector("#memory-browser-edit-toggle");
    U.memoryBrowserBulkBar = drawer.querySelector("#memory-browser-bulk-bar");
    U.memoryBrowserSelectAll = drawer.querySelector("#memory-browser-select-all");
    U.memoryBrowserSelectedCount = drawer.querySelector("#memory-browser-selected-count");
    U.memoryBrowserBulkDelete = drawer.querySelector("#memory-browser-bulk-delete");
    U.memoryBrowserThSelect = drawer.querySelector("#memory-browser-th-select");
    U.memoryBrowserThActions = drawer.querySelector("#memory-browser-th-actions");
    U.memoryBrowserEditBackdrop = drawer.querySelector("#memory-browser-edit-backdrop");
    U.memoryBrowserEditDialog = drawer.querySelector("#memory-browser-edit-dialog");
    U.memoryBrowserEditMemoryId = drawer.querySelector("#memory-browser-edit-memory-id");
    U.memoryBrowserEditBody = drawer.querySelector("#memory-browser-edit-body");
    U.memoryBrowserEditMinimal = drawer.querySelector("#memory-browser-edit-minimal");
    U.memoryBrowserEditSave = drawer.querySelector("[data-memory-browser-edit-save]");
    U.memoryBrowserClose?.addEventListener("click", () => closeMemoryBrowser());
    U.memoryBrowserDomainBar?.querySelectorAll("[data-memory-domain-mode]").forEach((button) => {
        button.addEventListener("click", () => setMemoryBrowserDomainMode(button.dataset.memoryDomainMode || ""));
    });
    U.memoryBrowserDomainPick?.addEventListener("click", () => void openMemoryDomainPicker());
    U.memoryBrowserRetired?.addEventListener("click", () => void openMemoryRetiredBrowser());
    U.memoryBrowserDream?.addEventListener("click", () => void runMemoryDreamTrigger());
    U.memoryBrowserBackdrop?.addEventListener("click", () => closeMemoryBrowser());
    U.memoryBrowserEditToggle?.addEventListener("click", () => toggleMemoryBrowserEditMode());
    U.memoryBrowserSelectAll?.addEventListener("change", () => {
        memoryBrowserToggleSelectAll(!!U.memoryBrowserSelectAll?.checked);
    });
    U.memoryBrowserBulkDelete?.addEventListener("click", () => requestMemoryBrowserDeleteSelected());
    U.memoryBrowserTbody?.addEventListener("change", (e) => {
        if (!(e.target instanceof Element)) return;
        const checkbox = e.target.closest("[data-memory-row-select]");
        if (!checkbox) return;
        memoryBrowserToggleRowSelected(checkbox.dataset.memoryRowSelect || "", !!checkbox.checked);
    });
    U.memoryBrowserTbody?.addEventListener("click", (e) => {
        if (!(e.target instanceof Element)) return;
        const noteTrigger = e.target.closest("[data-memory-note-ref]");
        if (noteTrigger) {
            e.preventDefault();
            e.stopPropagation();
            void openMemoryNotePreview(noteTrigger.dataset.memoryNoteRef || "");
            return;
        }
        const editTrigger = e.target.closest("[data-memory-row-edit]");
        if (editTrigger) {
            e.preventDefault();
            e.stopPropagation();
            openMemoryBrowserEditDialog(editTrigger.dataset.memoryRowEdit || "");
            return;
        }
        const deleteTrigger = e.target.closest("[data-memory-row-delete]");
        if (deleteTrigger) {
            e.preventDefault();
            e.stopPropagation();
            requestMemoryBrowserDelete([deleteTrigger.dataset.memoryRowDelete || ""].filter(Boolean), "single");
            return;
        }
        const warmTrigger = e.target.closest("[data-memory-row-uncompress]");
        if (warmTrigger) {
            e.preventDefault();
            e.stopPropagation();
            void runMemoryBrowserUncompress(warmTrigger.dataset.memoryRowUncompress || "");
        }
    });
    drawer.querySelectorAll("[data-memory-browser-edit-close], [data-memory-browser-edit-cancel]").forEach((button) => {
        button.addEventListener("click", () => closeMemoryBrowserEditDialog());
    });
    U.memoryBrowserEditBackdrop?.addEventListener("click", () => closeMemoryBrowserEditDialog());
    U.memoryBrowserEditSave?.addEventListener("click", () => requestMemoryBrowserEditSave());
    U.memoryBrowserDeleteDialog = drawer.querySelector("#memory-delete-dialog");
    U.memoryBrowserDeleteBackdrop = drawer.querySelector("#memory-delete-backdrop");
    U.memoryBrowserDeleteSubtitle = drawer.querySelector("#memory-delete-subtitle");
    U.memoryBrowserDeleteNotes = drawer.querySelector("#memory-delete-notes");
    U.memoryBrowserDeleteHint = drawer.querySelector(".memory-delete-hint");
    U.memoryBrowserDeleteConfirm = drawer.querySelector("[data-memory-delete-confirm]");
    drawer.querySelectorAll("[data-memory-delete-close], [data-memory-delete-cancel]").forEach((button) => {
        button.addEventListener("click", () => closeMemoryDeleteDialog());
    });
    U.memoryBrowserDeleteBackdrop?.addEventListener("click", () => closeMemoryDeleteDialog());
    U.memoryBrowserDeleteNotes?.addEventListener("click", (e) => {
        if (!(e.target instanceof Element)) return;
        const expandTrigger = e.target.closest("[data-delete-note-expand]");
        if (!expandTrigger) return;
        e.preventDefault();
        e.stopPropagation();
        void toggleDeleteNoteExpand(expandTrigger.dataset.deleteNoteExpand || "");
    });
    U.memoryBrowserDeleteConfirm?.addEventListener("click", () => confirmMemoryDeleteDialog());
    U.memoryBrowserSearch?.addEventListener("input", () => {
        S.memoryBrowser.search = U.memoryBrowserSearch.value || "";
        renderMemoryBrowserList();
    });
    drawer.querySelectorAll("[data-memory-sort]").forEach((th) => {
        const key = th.dataset.memorySort || "";
        const activate = () => toggleMemoryBrowserSort(key);
        th.addEventListener("click", activate);
        th.addEventListener("keydown", (e) => {
            if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                activate();
            }
        });
    });
}

function memoryBrowserFilteredItems() {
    const items = Array.isArray(S.memoryBrowser.items) ? S.memoryBrowser.items : [];
    const needle = String(S.memoryBrowser.search || "").trim().toLowerCase();
    if (!needle) return items;
    return items.filter((item) => {
        const haystack = [
            item?.memory_body,
            item?.minimal_memory,
            item?.memory_id,
            item?.source,
        ].map((value) => String(value || "").toLowerCase()).join("\n");
        return haystack.includes(needle);
    });
}

function memoryBrowserSortedItems(items) {
    const key = String(S.memoryBrowser.sortKey || "created_at");
    const dir = S.memoryBrowser.sortDir === "asc" ? 1 : -1;
    const list = [...items];
    list.sort((a, b) => {
        if (key === "refresh_count" || key === "passed_count") {
            const av = Number(a?.[key] || 0);
            const bv = Number(b?.[key] || 0);
            if (av === bv) return 0;
            return av < bv ? -dir : dir;
        }
        const av = String(a?.[key] || "");
        const bv = String(b?.[key] || "");
        const cmp = av.localeCompare(bv);
        if (cmp === 0) return 0;
        return cmp < 0 ? -dir : dir;
    });
    return list;
}

function renderMemoryBrowserList() {
    ensureMemoryBrowserUi();
    if (!U.memoryBrowserTbody) return;
    const filtered = memoryBrowserSortedItems(memoryBrowserFilteredItems());
    const editMode = !!S.memoryBrowser.editMode && !!S.memoryBrowser.mutationsEnabled;
    const columnCount = editMode ? 8 : 6;
    if (S.memoryBrowser.busy) {
        setInnerHtmlPreservingScroll(U.memoryBrowserTbody, `<tr><td colspan="${columnCount}" class="memory-browser-empty">正在加载当前记忆...</td></tr>`);
    } else if (!filtered.length) {
        const hasAny = Array.isArray(S.memoryBrowser.items) && S.memoryBrowser.items.length;
        setInnerHtmlPreservingScroll(U.memoryBrowserTbody, `<tr><td colspan="${columnCount}" class="memory-browser-empty">${hasAny ? "没有匹配的记忆。" : "当前没有记忆。"}</td></tr>`);
    } else {
        setInnerHtmlPreservingScroll(U.memoryBrowserTbody, filtered.map((item) => {
            const createdAt = formatCompactTime(item?.created_at) || String(item?.created_at || "-");
            const source = String(item?.source || "").trim() || "-";
            const memoryId = String(item?.memory_id || "").trim() || "-";
            const body = String(item?.memory_body || "").trim() || "-";
            const ownershipNoteRef = String(item?.note_ref || "").trim();
            const selectableId = String(item?.memory_id || "").trim();
            const checked = !!S.memoryBrowser.selected[selectableId];
            const actionBusy = String(S.memoryBrowser.actionBusy || "").trim();
            const rowBusy = !!actionBusy;
            // input 被藏成 1px 且 pointer-events:none，可点的盒子是兄弟 span；
            // 没有 label 承接点击时这一行只能靠全选，单条永远点不中。
            const selectCell = editMode
                ? `<td class="memory-browser-cell-select"><label class="memory-browser-row-select"><input type="checkbox" class="ui-checkbox-input" data-memory-row-select="${esc(selectableId)}"${checked ? " checked" : ""}${rowBusy ? " disabled" : ""} aria-label="选择记忆 ${esc(memoryId)}" /><span class="ui-checkbox-box" aria-hidden="true"></span></label></td>`
                : "";
            const actionsCell = editMode
                ? `
                <td class="memory-browser-cell-actions">
                    <button type="button" class="toolbar-btn ghost memory-browser-row-btn" data-memory-row-edit="${esc(selectableId)}"${rowBusy ? " disabled" : ""} title="修改这条记忆">
                        <i data-lucide="pencil" aria-hidden="true"></i>
                        修改
                    </button>
                    <button type="button" class="toolbar-btn danger memory-browser-row-btn" data-memory-row-delete="${esc(selectableId)}"${rowBusy ? " disabled" : ""} title="删除这条记忆">
                        <i data-lucide="trash-2" aria-hidden="true"></i>
                        删除
                    </button>
                    ${item?.is_compressed ? `
                    <button type="button" class="toolbar-btn ghost memory-browser-row-btn" data-memory-row-uncompress="${esc(selectableId)}"${rowBusy ? " disabled" : ""} title="回暖：让这条记忆在上下文里恢复全文">
                        <i data-lucide="sunrise" aria-hidden="true"></i>
                        回暖
                    </button>` : ""}
                </td>
                `
                : "";
            return `
                <tr${checked ? ' class="memory-browser-row-selected"' : ""}>
                    ${selectCell}
                    <td class="memory-browser-cell-nowrap">${esc(createdAt)}</td>
                    <td class="memory-browser-cell-nowrap">${esc(String(item?.refresh_count ?? 0))}</td>
                    <td class="memory-browser-cell-nowrap">${esc(String(item?.passed_count ?? 0))}</td>
                    <td class="memory-browser-cell-nowrap">${esc(source)}</td>
                    <td class="memory-browser-cell-nowrap">${esc(memoryId)}</td>
                    <td class="memory-browser-cell-body">${renderMemoryTextWithNoteRefs(body)}${renderMemoryDowngradedChip(item?.is_compressed)}${renderMemoryNoteOwnershipChip(ownershipNoteRef)}</td>
                    ${actionsCell}
                </tr>
            `;
        }).join(""));
    }
    const total = Array.isArray(S.memoryBrowser.items) ? S.memoryBrowser.items.length : 0;
    if (U.memoryBrowserStatus) {
        const errorText = String(S.memoryBrowser.error || "").trim();
        if (errorText) {
            U.memoryBrowserStatus.textContent = errorText;
            U.memoryBrowserStatus.classList.add("is-error");
        } else {
            U.memoryBrowserStatus.textContent = `共 ${total} 条记忆${S.memoryBrowser.search ? `，筛选出 ${filtered.length} 条` : ""}`;
            U.memoryBrowserStatus.classList.remove("is-error");
        }
    }
    if (U.memoryBrowserSubtitle) {
        U.memoryBrowserSubtitle.textContent = `共 ${total} 条 · 点击「创建时间 / 刷新值 / 通过次数」表头可排序。`;
    }
    U.memoryBrowserDrawer?.querySelectorAll("[data-sort-ind]").forEach((ind) => {
        const key = ind.dataset.sortInd || "";
        const active = key === S.memoryBrowser.sortKey;
        ind.textContent = active ? (S.memoryBrowser.sortDir === "asc" ? " ↑" : " ↓") : "";
    });
    renderMemoryBrowserEditState();
    icons();
}

function memoryBrowserSelectedIds() {
    const selected = S.memoryBrowser.selected || {};
    const items = Array.isArray(S.memoryBrowser.items) ? S.memoryBrowser.items : [];
    const knownIds = new Set(items.map((item) => String(item?.memory_id || "").trim()).filter(Boolean));
    return Object.keys(selected).filter((id) => selected[id] && knownIds.has(id));
}

function renderMemoryBrowserEditState() {
    const editMode = !!S.memoryBrowser.editMode && !!S.memoryBrowser.mutationsEnabled;
    if (U.memoryBrowserThSelect) U.memoryBrowserThSelect.hidden = !editMode;
    if (U.memoryBrowserThActions) U.memoryBrowserThActions.hidden = !editMode;
    if (U.memoryBrowserBulkBar) U.memoryBrowserBulkBar.hidden = !editMode;
    if (U.memoryBrowserEditToggle) {
        U.memoryBrowserEditToggle.disabled = !S.memoryBrowser.mutationsEnabled;
        U.memoryBrowserEditToggle.textContent = editMode ? "完成" : "编辑";
        U.memoryBrowserEditToggle.title = S.memoryBrowser.mutationsEnabled
            ? (editMode ? "退出编辑模式" : "进入编辑模式：批量选择、修改与删除记忆")
            : "编辑不可用：服务端未启用 G3KU_ENABLE_MEMORY_ADMIN_MUTATIONS";
    }
    const selectedIds = memoryBrowserSelectedIds();
    const filtered = memoryBrowserSortedItems(memoryBrowserFilteredItems());
    if (U.memoryBrowserSelectAll) {
        const filteredIds = filtered.map((item) => String(item?.memory_id || "").trim()).filter(Boolean);
        U.memoryBrowserSelectAll.checked = filteredIds.length > 0 && filteredIds.every((id) => selectedIds.includes(id));
        U.memoryBrowserSelectAll.disabled = !editMode || !filteredIds.length || !!S.memoryBrowser.actionBusy;
    }
    if (U.memoryBrowserSelectedCount) {
        U.memoryBrowserSelectedCount.textContent = `已选 ${selectedIds.length} 条`;
    }
    if (U.memoryBrowserBulkDelete) {
        U.memoryBrowserBulkDelete.disabled = !editMode || !selectedIds.length || !!S.memoryBrowser.actionBusy;
    }
    if (U.memoryBrowserEditDialog) {
        const dialogOpen = !!S.memoryBrowser.editDialog.open;
        U.memoryBrowserEditDialog.hidden = !dialogOpen;
        U.memoryBrowserEditDialog.setAttribute("aria-hidden", dialogOpen ? "false" : "true");
        if (U.memoryBrowserEditBackdrop) {
            U.memoryBrowserEditBackdrop.hidden = !dialogOpen;
            U.memoryBrowserEditBackdrop.setAttribute("aria-hidden", dialogOpen ? "false" : "true");
        }
        if (U.memoryBrowserEditSave) U.memoryBrowserEditSave.disabled = !!S.memoryBrowser.editDialog.busy;
    }
}

function toggleMemoryBrowserEditMode() {
    if (!S.memoryBrowser.mutationsEnabled) {
        showToast({
            title: "编辑不可用",
            text: "服务端未启用记忆运维变更（G3KU_ENABLE_MEMORY_ADMIN_MUTATIONS）。",
            kind: "warn",
            durationMs: 5000,
        });
        return;
    }
    S.memoryBrowser.editMode = !S.memoryBrowser.editMode;
    S.memoryBrowser.selected = {};
    renderMemoryBrowserList();
}

function memoryBrowserToggleRowSelected(memoryId, checked) {
    const normalized = String(memoryId || "").trim();
    if (!normalized) return;
    const selected = { ...(S.memoryBrowser.selected || {}) };
    if (checked) {
        selected[normalized] = true;
    } else {
        delete selected[normalized];
    }
    S.memoryBrowser.selected = selected;
    renderMemoryBrowserList();
}

function memoryBrowserToggleSelectAll(checked) {
    const filtered = memoryBrowserSortedItems(memoryBrowserFilteredItems());
    const selected = { ...(S.memoryBrowser.selected || {}) };
    filtered.forEach((item) => {
        const id = String(item?.memory_id || "").trim();
        if (!id) return;
        if (checked) {
            selected[id] = true;
        } else {
            delete selected[id];
        }
    });
    S.memoryBrowser.selected = selected;
    renderMemoryBrowserList();
}

function requestMemoryBrowserDeleteSelected() {
    const selectedIds = memoryBrowserSelectedIds();
    if (!selectedIds.length) return;
    requestMemoryBrowserDelete(selectedIds, "bulk");
}

function requestMemoryBrowserDelete(memoryIds, scope = "bulk") {
    const ids = [...new Set((Array.isArray(memoryIds) ? memoryIds : [memoryIds]).map((id) => String(id || "").trim()).filter(Boolean))];
    if (!ids.length || S.memoryBrowser.actionBusy) return;
    if (!S.memoryBrowser.mutationsEnabled) {
        showToast({
            title: "删除不可用",
            text: "服务端未启用记忆运维变更（G3KU_ENABLE_MEMORY_ADMIN_MUTATIONS）。",
            kind: "warn",
            durationMs: 5000,
        });
        return;
    }
    openMemoryDeleteDialog(ids);
}

function openMemoryDeleteDialog(memoryIds) {
    const items = Array.isArray(S.memoryBrowser.items) ? S.memoryBrowser.items : [];
    const idSet = new Set(memoryIds);
    const refs = [];
    items.forEach((item) => {
        if (!idSet.has(String(item?.memory_id || "").trim())) return;
        // 归属读 `note_ref` 列：正文里的记号已被写闸禁止、启动时也被剥掉，扫文本恒得空集。
        const ref = String(item?.note_ref || "").trim();
        if (ref && !refs.includes(ref)) refs.push(ref);
    });
    S.memoryBrowser.deleteDialog = {
        open: true,
        memoryIds,
        busy: false,
        notes: refs.map((ref) => ({
            ref,
            expanded: false,
            body: "",
            loaded: false,
            loading: false,
        })),
    };
    renderMemoryDeleteDialog();
}

function closeMemoryDeleteDialog() {
    if (S.memoryBrowser.deleteDialog.busy) return;
    S.memoryBrowser.deleteDialog = { open: false, memoryIds: [], notes: [], busy: false };
    renderMemoryDeleteDialog();
}

function renderMemoryDeleteDialog() {
    ensureMemoryBrowserUi();
    const dialog = U.memoryBrowserDeleteDialog;
    const backdrop = U.memoryBrowserDeleteBackdrop;
    const state = S.memoryBrowser.deleteDialog || {};
    const open = !!state.open;
    if (dialog) {
        dialog.hidden = !open;
        dialog.setAttribute("aria-hidden", open ? "false" : "true");
    }
    if (backdrop) {
        backdrop.hidden = !open;
        backdrop.setAttribute("aria-hidden", open ? "false" : "true");
    }
    if (!open) return;
    const subtitle = U.memoryBrowserDeleteSubtitle;
    if (subtitle) {
        subtitle.textContent = `将删除 ${state.memoryIds.length} 条记忆；删除后 MEMORY.md 镜像会同步重建，操作不可撤销。`;
    }
    const notesHost = U.memoryBrowserDeleteNotes;
    const hasNotes = !!(state.notes || []).length;
    if (U.memoryBrowserDeleteHint) U.memoryBrowserDeleteHint.hidden = !hasNotes;
    if (notesHost) {
        // 这批记忆不持有 note 时整段不出现：没有动作也没有内容的段落只会把确认框撑高
        notesHost.innerHTML = hasNotes ? state.notes.map((note) => `
            <div class="memory-delete-note-row${note.expanded ? " is-expanded" : ""}">
                <span class="memory-delete-note-ref">${esc(note.ref)}</span>
                <button type="button" class="toolbar-btn ghost memory-delete-note-expand" data-delete-note-expand="${esc(note.ref)}" aria-expanded="${note.expanded ? "true" : "false"}">
                    ${note.expanded ? "收起" : "展开内容"}
                </button>
                ${note.expanded ? `<pre class="memory-delete-note-body">${note.loading ? "正在加载 note 正文..." : esc(String(note.body || "").trim() || "（空 note）")}</pre>` : ""}
            </div>
        `).join("") : "";
    }
    const confirmButton = U.memoryBrowserDeleteConfirm;
    if (confirmButton) confirmButton.disabled = !!state.busy;
    icons();
}

async function toggleDeleteNoteExpand(ref) {
    const state = S.memoryBrowser.deleteDialog;
    const note = (state.notes || []).find((item) => item.ref === ref);
    if (!note || note.loading) return;
    note.expanded = !note.expanded;
    if (note.expanded && !note.loaded) {
        note.loading = true;
        renderMemoryDeleteDialog();
        try {
            const item = await ApiClient.getMemoryNote(ref, "", memoryBrowserDomainQuery());
            note.body = String(item?.body || "");
            note.loaded = true;
        } catch (error) {
            note.body = `加载失败：${error?.message || "读取记忆 note 失败"}`;
            note.loaded = true;
        } finally {
            note.loading = false;
            renderMemoryDeleteDialog();
        }
        return;
    }
    renderMemoryDeleteDialog();
}

function confirmMemoryDeleteDialog() {
    const state = S.memoryBrowser.deleteDialog;
    if (!state.open || state.busy) return;
    state.busy = true;
    renderMemoryDeleteDialog();
    void runMemoryBrowserDelete(state.memoryIds);
}

function openMemoryBrowserEditDialog(memoryId) {
    const normalized = String(memoryId || "").trim();
    if (!normalized || S.memoryBrowser.actionBusy) return;
    if (!S.memoryBrowser.mutationsEnabled) {
        showToast({
            title: "修改不可用",
            text: "服务端未启用记忆运维变更（G3KU_ENABLE_MEMORY_ADMIN_MUTATIONS）。",
            kind: "warn",
            durationMs: 5000,
        });
        return;
    }
    const items = Array.isArray(S.memoryBrowser.items) ? S.memoryBrowser.items : [];
    const target = items.find((item) => String(item?.memory_id || "").trim() === normalized);
    if (!target) {
        showToast({ title: "未找到记忆", text: "该记忆可能已被删除，请刷新列表。", kind: "warn" });
        return;
    }
    S.memoryBrowser.editDialog = {
        open: true,
        memoryId: normalized,
        body: String(target?.memory_body || ""),
        minimal: String(target?.minimal_memory || ""),
        busy: false,
    };
    renderMemoryBrowserEditState();
    if (U.memoryBrowserEditMemoryId) U.memoryBrowserEditMemoryId.value = normalized;
    if (U.memoryBrowserEditBody) U.memoryBrowserEditBody.value = S.memoryBrowser.editDialog.body;
    if (U.memoryBrowserEditMinimal) U.memoryBrowserEditMinimal.value = S.memoryBrowser.editDialog.minimal;
    U.memoryBrowserEditBody?.focus();
}

function closeMemoryBrowserEditDialog() {
    if (S.memoryBrowser.editDialog.busy) return;
    S.memoryBrowser.editDialog = { ...S.memoryBrowser.editDialog, open: false };
    renderMemoryBrowserEditState();
}

function requestMemoryBrowserEditSave() {
    const dialog = S.memoryBrowser.editDialog || {};
    if (!dialog.open || dialog.busy) return;
    const memoryId = String(dialog.memoryId || "").trim();
    const body = String(U.memoryBrowserEditBody?.value ?? dialog.body ?? "");
    const minimal = String(U.memoryBrowserEditMinimal?.value ?? dialog.minimal ?? "");
    if (!memoryId) return;
    if (!body.trim()) {
        showToast({ title: "内容不能为空", text: "记忆内容为必填项。", kind: "warn" });
        return;
    }
    // 二次确认：内部弹窗确认后才真正提交修改
    openConfirm({
        title: "保存记忆修改",
        text: "确定保存对这条记忆的修改吗？保存后 MEMORY.md 镜像会同步重建。",
        confirmLabel: "保存",
        confirmKind: "danger",
        onConfirm: () => void runMemoryBrowserEditSave(memoryId, body, minimal),
    });
}

function toggleMemoryBrowserSort(key) {
    const normalized = String(key || "").trim();
    if (!normalized) return;
    if (S.memoryBrowser.sortKey === normalized) {
        S.memoryBrowser.sortDir = S.memoryBrowser.sortDir === "asc" ? "desc" : "asc";
    } else {
        S.memoryBrowser.sortKey = normalized;
        S.memoryBrowser.sortDir = normalized === "created_at" ? "desc" : "desc";
    }
    renderMemoryBrowserList();
}

function renderMemoryBrowserDomainBar() {
    ensureMemoryDomainState();
    const state = S.memoryBrowserDomain;
    U.memoryBrowserDomainBar?.querySelectorAll("[data-memory-domain-mode]").forEach((button) => {
        const active = String(button.dataset.memoryDomainMode || "") === state.mode;
        button.classList.toggle("is-active", active);
        button.setAttribute("aria-selected", active ? "true" : "false");
    });
    if (U.memoryBrowserDomainPick) U.memoryBrowserDomainPick.hidden = state.mode !== "private";
    if (U.memoryBrowserDomainLabel) {
        U.memoryBrowserDomainLabel.textContent = state.mode === "private"
            ? (state.domainKey ? state.label : "请选择会话")
            : "全局记忆";
    }
}

function memoryDomainPickerTabs() {
    return [
        { kind: "dm", title: "外部私聊" },
        { kind: "session", title: "本地会话" },
        { kind: "group", title: "群会话" },
    ];
}

function renderMemoryDomainPickerBody() {
    ensureMemoryDomainState();
    const state = S.memoryDomainPicker;
    if (state.loading) return '<div class="empty-state compact">正在加载会话...</div>';
    if (state.error) {
        return `<div class="memory-local-sync-error" role="alert"><p>${esc(state.error)}</p></div>`;
    }
    const domains = (S.memoryDomains || []).filter((item) => String(item?.domain || "") === "private");
    // Operator DMs use the session store but still belong in the external DM tab.
    const tabKind = (item) => item.kind === "session" && String(item.session_key || "").startsWith("ext:")
        ? "dm" : item.kind;
    const tabs = memoryDomainPickerTabs().map((tab) => ({
        ...tab,
        count: domains.filter((item) => tabKind(item) === tab.kind).length,
    }));
    const activeTab = tabs.some((tab) => tab.kind === state.tab) ? state.tab : tabs[0].kind;
    const activeItems = domains
        .filter((item) => tabKind(item) === activeTab)
        .sort((left, right) => String(right?.updated_at || "").localeCompare(String(left?.updated_at || "")));
    const tabHtml = tabs.map((tab) => `
        <button type="button" class="memory-local-sync-tab ${tab.kind === activeTab ? "is-active" : ""}"
            data-memory-domain-tab="${esc(tab.kind)}" role="tab"
            aria-selected="${tab.kind === activeTab ? "true" : "false"}">
            ${esc(tab.title)}<span>${tab.count}</span>
        </button>
    `).join("");
    const listHtml = activeItems.length
        ? `<div class="memory-local-sync-list" role="tabpanel">${activeItems.map((item) => {
            const key = String(item?.domain_key || "").trim();
            const title = String(item?.title || key);
            const preview = String(item?.preview_text || "").trim() || (item?.exists ? "已有私有记忆" : "还没有私有记忆");
            return `
                <div class="memory-local-sync-row">
                    <button type="button" class="memory-domain-pick-row" data-memory-domain-pick="${esc(key)}"
                        data-memory-domain-label="${esc(title)}">
                        <span class="memory-local-sync-row-title">${esc(title)}</span>
                        <span class="memory-local-sync-row-preview">${esc(preview)}</span>
                    </button>
                </div>
            `;
        }).join("")}</div>`
        : '<div class="empty-state compact">这个分类下没有可选的会话。</div>';
    return `
        <p class="memory-local-sync-intro">选择要查看的会话。</p>
        <div class="memory-local-sync-tabs" role="tablist">${tabHtml}</div>
        ${listHtml}
    `;
}

function renderMemoryDomainPicker() {
    ensureMemoryDomainState();
    const state = S.memoryDomainPicker;
    if (U.memoryDomainPickerBackdrop) {
        U.memoryDomainPickerBackdrop.hidden = !state.open;
        U.memoryDomainPickerBackdrop.classList.toggle("is-open", state.open);
        U.memoryDomainPickerBackdrop.setAttribute("aria-hidden", state.open ? "false" : "true");
    }
    if (U.memoryDomainPickerBody) {
        setInnerHtmlPreservingScroll(U.memoryDomainPickerBody, renderMemoryDomainPickerBody());
    }
}

function renderMemoryBrowser() {
    ensureMemoryBrowserUi();
    renderMemoryBrowserDomainBar();
    renderMemoryBrowserList();
    setDrawerOpen(U.memoryBrowserBackdrop, U.memoryBrowserDrawer, !!S.memoryBrowser.open);
}

function closeMemoryBrowser() {
    S.memoryBrowser.open = false;
    S.memoryBrowser.editMode = false;
    S.memoryBrowser.selected = {};
    S.memoryBrowser.editDialog = { open: false, memoryId: "", body: "", minimal: "", busy: false };
    renderMemoryBrowser();
}

function memoryDomainMissingError(error) {
    const text = String(error?.message || "").trim().toLowerCase();
    return text.includes("unknown memory domain") || text.includes("memory_domain_not_found");
}

async function loadMemoryBrowser() {
    ensureMemoryBrowserUi();
    if (!memoryBrowserDomainQuery()) {
        S.memoryBrowser.items = [];
        S.memoryBrowser.total = 0;
        S.memoryBrowser.error = "";
        S.memoryBrowser.busy = false;
        renderMemoryBrowser();
        return;
    }
    S.memoryBrowser.busy = true;
    S.memoryBrowser.error = "";
    S.memoryBrowser.requestToken += 1;
    const requestToken = S.memoryBrowser.requestToken;
    renderMemoryBrowser();
    try {
        const payload = await ApiClient.getCurrentMemories("", memoryBrowserDomainQuery());
        if (requestToken !== S.memoryBrowser.requestToken) return;
        S.memoryBrowser.items = Array.isArray(payload?.items) ? payload.items : [];
        S.memoryBrowser.total = normalizeInt(payload?.total, S.memoryBrowser.items.length);
        S.memoryBrowser.mutationsEnabled = !!payload?.mutationsEnabled;
        if (!S.memoryBrowser.mutationsEnabled) {
            S.memoryBrowser.editMode = false;
            S.memoryBrowser.selected = {};
            S.memoryBrowser.editDialog = { open: false, memoryId: "", body: "", minimal: "", busy: false };
        }
        S.memoryBrowser.error = "";
    } catch (error) {
        if (requestToken !== S.memoryBrowser.requestToken) return;
        // 这个会话还没有私有记忆：读道回 404，按空列表处理，不是加载失败。
        if (memoryDomainMissingError(error)) {
            S.memoryBrowser.items = [];
            S.memoryBrowser.total = 0;
            S.memoryBrowser.error = "";
            return;
        }
        S.memoryBrowser.error = error?.message || "当前记忆加载失败";
        showToast({ title: "记忆加载失败", text: S.memoryBrowser.error, kind: "error" });
    } finally {
        if (requestToken === S.memoryBrowser.requestToken) {
            S.memoryBrowser.busy = false;
            renderMemoryBrowser();
        }
    }
}

async function openMemoryBrowser() {
    ensureMemoryBrowserUi();
    S.memoryBrowser.open = true;
    renderMemoryBrowser();
    await loadMemoryBrowser();
}

function setMemoryCardExpanded(kind, key, expanded) {
    const target = kind === "processed" ? S.memoryProcessedExpanded : S.memoryQueueExpanded;
    if (!key) return;
    target[key] = !!expanded;
}

function setInnerHtmlPreservingScroll(el, html) {
    if (!el) return;
    if (el.innerHTML === html) return;
    const previousTop = el.scrollTop;
    const previousLeft = el.scrollLeft;
    el.innerHTML = html;
    el.scrollTop = previousTop;
    el.scrollLeft = previousLeft;
}

function renderMemoryAdminActions() {
    if (!U.memoryAdminActions) return;
    U.memoryAdminActions.hidden = true;
    U.memoryAdminActions.setAttribute("aria-hidden", "true");
    U.memoryAdminActions.replaceChildren();
}

function renderMemoryLocalSyncRow(item) {
    const key = String(item?.session_key || "").trim();
    const checked = memoryLocalSyncChecked(item);
    const disabled = Boolean(ensureMemoryLocalSyncState().busy || ensureMemoryLocalSyncState().loading);
    const preview = String(item?.preview_text || "").trim() || "暂无消息";
    return `
        <div class="memory-local-sync-row">
            <div class="memory-local-sync-row-text">
                <span class="memory-local-sync-row-title">${esc(item?.title || key)}</span>
                <span class="memory-local-sync-row-preview">${esc(preview)}</span>
            </div>
            <label class="ui-checkbox-row">
                <input class="ui-checkbox-input" type="checkbox" data-memory-local-sync-session="${esc(key)}"
                    ${checked ? "checked" : ""} ${disabled ? "disabled" : ""}
                    aria-label="${esc(`隔离 ${item?.title || key}，禁止其读写全局记忆`)}">
                <span class="ui-checkbox-box" aria-hidden="true"></span>
                <span>隔离</span>
            </label>
        </div>
    `;
}

function renderMemoryLocalSyncBody() {
    const state = ensureMemoryLocalSyncState();
    if (state.loading) {
        return '<div class="empty-state compact">正在加载记忆隔离设置...</div>';
    }
    if (state.error) {
        return `
            <div class="memory-local-sync-error" role="alert">
                <p>${esc(state.error)}</p>
                <button type="button" class="toolbar-btn ghost" data-memory-local-sync-retry>重新加载</button>
            </div>
        `;
    }
    const tabs = [
        { kind: "local", title: "本地会话" },
        { kind: "dm", title: "外部私聊" },
        { kind: "group", title: "群会话" },
    ].map((tab) => ({
        ...tab,
        count: state.items.filter((item) => String(item?.session_kind || "") === tab.kind).length,
    })).filter((tab) => tab.count > 0);
    if (!tabs.length) {
        return '<div class="empty-state compact">当前没有可配置的会话。</div>';
    }
    const activeTab = tabs.some((tab) => tab.kind === state.tab) ? state.tab : tabs[0].kind;
    const activeItems = state.items
        .filter((item) => String(item?.session_kind || "") === activeTab)
        .sort((left, right) => String(right?.updated_at || "").localeCompare(String(left?.updated_at || "")));
    const tabHtml = tabs.map((tab) => `
        <button type="button" class="memory-local-sync-tab ${tab.kind === activeTab ? "is-active" : ""}"
            data-memory-local-sync-tab="${esc(tab.kind)}" role="tab"
            aria-selected="${tab.kind === activeTab ? "true" : "false"}">
            ${esc(tab.title)}<span>${tab.count}</span>
        </button>
    `).join("");
    const listHtml = activeItems.length
        ? `<div class="memory-local-sync-list" role="tabpanel">${activeItems.map(renderMemoryLocalSyncRow).join("")}</div>`
        : '<div class="empty-state compact">这个分类下没有会话。</div>';
    return `
        <p class="memory-local-sync-intro">勾选后，会话与同步记忆的任务只能使用该会话的私有记忆，无法读取、修改或向上下文注入全局记忆。群聊和第三方私聊默认隔离，本地会话和操作员私聊默认不隔离。</p>
        <div class="memory-local-sync-tabs" role="tablist">${tabHtml}</div>
        ${listHtml}
    `;
}

function renderMemoryLocalSyncSettings() {
    const state = ensureMemoryLocalSyncState();
    if (U.memoryLocalSyncBackdrop) {
        U.memoryLocalSyncBackdrop.hidden = !state.open;
        U.memoryLocalSyncBackdrop.classList.toggle("is-open", state.open);
        U.memoryLocalSyncBackdrop.setAttribute("aria-hidden", state.open ? "false" : "true");
    }
    if (U.memoryLocalSyncDialog) {
        U.memoryLocalSyncDialog.setAttribute("aria-hidden", state.open ? "false" : "true");
    }
    if (U.memoryLocalSyncBody) {
        setInnerHtmlPreservingScroll(U.memoryLocalSyncBody, renderMemoryLocalSyncBody());
    }
    if (U.memoryLocalSyncSave) {
        U.memoryLocalSyncSave.disabled = state.loading || state.busy || !memoryLocalSyncDirty();
        U.memoryLocalSyncSave.textContent = state.busy ? "保存中..." : "保存";
    }
    if (U.memoryLocalSyncClose) U.memoryLocalSyncClose.disabled = state.busy;
    if (U.memoryLocalSyncCancel) U.memoryLocalSyncCancel.disabled = state.busy;
}

function renderMemoryMetaItem(label, value) {
    return `<span class="memory-card-meta-item"><span class="memory-card-meta-label">${esc(label)}</span><span class="memory-card-meta-value">${esc(value)}</span></span>`;
}

function renderMemoryView() {
    renderMemoryAdminActions();
    if (U.memoryQueueList) {
        if (S.memoryBusy && !S.memoryQueueItems.length) {
            setInnerHtmlPreservingScroll(U.memoryQueueList, '<div class="empty-state compact">正在加载记忆队列...</div>');
        } else if (!S.memoryQueueItems.length) {
            setInnerHtmlPreservingScroll(U.memoryQueueList, '<div class="empty-state compact">当前没有未出队记忆。</div>');
        } else {
            setInnerHtmlPreservingScroll(U.memoryQueueList, S.memoryQueueItems.map((item) => renderMemoryQueueCard(item)).join(""));
        }
    }
    if (U.memoryProcessedList) {
        if (S.memoryBusy && !S.memoryProcessedItems.length) {
            setInnerHtmlPreservingScroll(U.memoryProcessedList, '<div class="empty-state compact">正在加载已处理批次...</div>');
        } else if (!S.memoryProcessedItems.length) {
            setInnerHtmlPreservingScroll(U.memoryProcessedList, '<div class="empty-state compact">当前还没有已处理记忆。</div>');
        } else {
            setInnerHtmlPreservingScroll(U.memoryProcessedList, S.memoryProcessedItems.map((item) => renderMemoryProcessedCard(item)).join(""));
        }
    }
    // 失败记忆板块按需显示：仅当存在停车记录时出现，避免常态下挤占待处理队列
    const hasFailedMemories = S.memoryFailedTotal > 0 || S.memoryFailedItems.length > 0;
    if (U.memoryFailedPanel) U.memoryFailedPanel.hidden = !hasFailedMemories;
    if (U.memoryFailedList) {
        if (S.memoryBusy && !S.memoryFailedItems.length) {
            setInnerHtmlPreservingScroll(U.memoryFailedList, '<div class="empty-state compact">正在加载失败记忆...</div>');
        } else if (!S.memoryFailedItems.length) {
            setInnerHtmlPreservingScroll(U.memoryFailedList, '<div class="empty-state compact">没有失败停车的记忆。</div>');
        } else {
            setInnerHtmlPreservingScroll(U.memoryFailedList, S.memoryFailedItems.map((item) => renderMemoryFailedCard(item)).join(""));
        }
    }
    if (U.memoryQueueInfo) U.memoryQueueInfo.textContent = `共 ${S.memoryQueueTotal} 项`;
    if (U.memoryProcessedInfo) U.memoryProcessedInfo.textContent = `共 ${S.memoryProcessedTotal} 项`;
    if (U.memoryFailedInfo) U.memoryFailedInfo.textContent = `共 ${S.memoryFailedTotal} 项`;
    if (U.memoryQueueMore) U.memoryQueueMore.disabled = S.memoryBusy || !S.memoryQueueHasMore;
    if (U.memoryProcessedMore) U.memoryProcessedMore.disabled = S.memoryBusy || !S.memoryProcessedHasMore;
    if (U.memoryFailedMore) U.memoryFailedMore.disabled = S.memoryBusy || !S.memoryFailedHasMore;
    if (U.memoryBrowserDream) U.memoryBrowserDream.disabled = !!S.memoryDreamBusy;
    renderMemoryDetailPreview();
    icons();
}

function memoryQueueSourceLabel(item) {
    const decision = String(item?.decision_source || "").trim().toLowerCase();
    const trigger = String(item?.trigger_source || "").trim().toLowerCase();
    if (decision === "user") return "用户指令";
    if (trigger.startsWith("autonomous_review")) return "自动复核";
    if (trigger) return "工具调用";
    return "自动触发";
}

function memoryQueueLiveProgressText(item) {
    const prog = item?.live_progress || {};
    const usage = prog.usage || {};
    const rounds = Number(prog.rounds || 0) || 0;
    const input = Number(usage.input_tokens || 0) || 0;
    const output = Number(usage.output_tokens || 0) || 0;
    const cache = Number(usage.cache_read_tokens || 0) || 0;
    const phase = String(prog.phase || "").trim().toLowerCase();
    const groupIndex = Number(prog.group_index || 0) || 0;
    const groupTotal = Number(prog.group_total || 0) || 0;
    const phaseText = phase === "apply" && groupTotal > 0
        ? `落地 ${groupIndex}/${groupTotal}`
        : (phase === "review" ? "审查中" : "");
    const prefix = phaseText ? `${phaseText} · ` : "";
    return `${prefix}第 ${rounds} 轮 · 入 ${input} / 出 ${output} / 缓存 ${cache}`;
}

function renderMemoryQueueCard(item) {
    const requestId = String(item?.request_id || "").trim();
    const isProcessing = String(item?.status || "").trim().toLowerCase() === "processing";
    const cancelRequested = isProcessing && Boolean(item?.cancel_requested);
    const statusText = cancelRequested ? "取消中" : memoryStatusLabel(item?.status);
    const createdAt = formatCompactTime(item?.created_at) || String(item?.created_at || "");
    const cancelBusy = String(S.memoryQueueCancelBusy || "").trim();
    const cancelDisabled = cancelRequested || (cancelBusy && cancelBusy === requestId);
    const cancelLabel = cancelRequested ? "取消中" : (isProcessing ? "取消处理" : "取消请求");
    const isDream = memoryIsDreamItem(item);
    const cancelTitle = cancelRequested
        ? (isDream
            ? "已请求取消：当前组结束后停止，已提交的整理组会保留"
            : "已请求取消：当前步骤结束后停止，本次修改回滚到处理前")
        : (isProcessing
            ? (isDream
                ? "取消处理：当前组结束后停止，已提交的整理组会保留"
                : "取消处理：当前步骤结束后停止，本次修改回滚到处理前")
            : "取消这条记忆请求（不再处理）");
    const dreamScope = memoryDreamScopeOf(item);
    let preview;
    if (memoryIsDreamItem(item) && dreamScope) {
        const memoryCount = Number(dreamScope.memory_count || (Array.isArray(dreamScope.memories) ? dreamScope.memories.length : 0)) || 0;
        const noteCount = Number(dreamScope.note_count || (Array.isArray(dreamScope.notes) ? dreamScope.notes.length : 0)) || 0;
        const scopeLabel = memoryDreamIsFullScope(dreamScope) ? "全量整理" : "整理簇";
        preview = `${scopeLabel}：${memoryCount} 条记忆 / ${noteCount} 份笔记 · ${memoryDreamReasonLabel(dreamScope.reason)}`;
    } else {
        const body = String(item?.payload_text || "").replace(/\s+/g, " ").trim();
        preview = body.length > MEMORY_QUEUE_BODY_CHARS
            ? `${body.slice(0, MEMORY_QUEUE_BODY_CHARS)}…`
            : body;
    }
    const headMeta = isProcessing
        ? `<span class="memory-card-live" title="实时轮次与 token 消耗">${esc(memoryQueueLiveProgressText(item))}</span>`
        : `<span class="memory-card-source">${esc(memoryQueueSourceLabel(item))}</span>`;
    return `
        <article class="memory-card memory-card-queue" data-memory-card="queue" data-memory-detail-open="queue" data-memory-detail-key="${esc(requestId)}" role="button" tabindex="0" aria-label="打开队列请求详情">
            <div class="memory-card-head">
                <div class="memory-card-minimal-status">
                    <span class="status-badge" data-status="${esc(String(item?.status || "pending"))}">${esc(statusText)}</span>
                </div>
                ${headMeta}
                <span class="memory-card-time">${esc(createdAt || "-")}</span>
                <span class="memory-card-arrow" aria-hidden="true">›</span>
            </div>
            <p class="memory-card-body">${esc(preview || "（无正文）")}</p>
            <div class="memory-card-footer">
                <button type="button" class="memory-queue-cancel-btn" data-memory-queue-cancel="${esc(requestId)}" title="${esc(cancelTitle)}" aria-label="${esc(cancelLabel)} ${esc(requestId)}"${cancelDisabled ? " disabled" : ""}>${esc(cancelLabel)}</button>
            </div>
        </article>
    `;
}

function renderMemoryOpChips(kinds) {
    return kinds.map((kind) => {
        const { label, icon } = MEMORY_OP_KINDS[kind];
        return `<span class="memory-op-chip" data-op="${esc(kind)}" title="${esc(label)}"><i data-lucide="${icon}" aria-hidden="true"></i>${esc(label)}</span>`;
    }).join("");
}

function renderMemoryProcessedCard(item) {
    const batchId = String(item?.batch_id || "").trim();
    const statusLabel = memoryProcessedOpLabel(item);
    const opKinds = memoryProcessedOpKinds(item);
    const processedAt = formatCompactTime(item?.processed_at) || String(item?.processed_at || "");
    const statusSlot = opKinds.length
        ? renderMemoryOpChips(opKinds)
        : `<span class="memory-op-chip" data-op="nochange"><i data-lucide="minus" aria-hidden="true"></i>${esc(statusLabel)}</span>`;
    return `
        <article class="memory-card memory-card-compact" data-memory-card="processed" data-memory-detail-open="processed" data-memory-detail-key="${esc(batchId)}" role="button" tabindex="0" aria-label="打开已处理批次详情">
            <div class="memory-card-summary">
                <div class="memory-card-minimal-row">
                    <div class="memory-card-minimal-status">
                        ${statusSlot}
                        ${String(item?.status || "").trim().toLowerCase() === "partially_applied"
                            ? '<span class="memory-op-chip" data-op="partial"><i data-lucide="rotate-ccw" aria-hidden="true"></i>部分应用</span>'
                            : ""}
                        ${renderMemoryMergedChip(item)}
                        ${renderMemoryDreamPlanChip(item)}
                    </div>
                    <div class="memory-card-minimal-trailing">
                        <span class="memory-card-time">${esc(processedAt || "-")}</span>
                        <span class="memory-card-arrow" aria-hidden="true">›</span>
                    </div>
                </div>
            </div>
        </article>
    `;
}

function requestMemoryFailedDiscard(failedId) {
    const target = String(failedId || "").trim();
    if (!target) return;
    openConfirm({
        title: "放弃失败记忆",
        text: "放弃后这批记忆将不再重试，并写入已处理历史的废弃终态记录。确定放弃吗？",
        confirmLabel: "放弃",
        confirmKind: "danger",
        onConfirm: () => void runMemoryFailedAction("discard", target),
    });
}

function requestMemoryQueueCancel(requestId) {
    const target = String(requestId || "").trim();
    if (!target) return;
    const item = (Array.isArray(S.memoryQueueItems) ? S.memoryQueueItems : [])
        .find((entry) => String(entry?.request_id || "").trim() === target) || null;
    const isProcessing = String(item?.status || "").trim().toLowerCase() === "processing";
    openConfirm({
        title: isProcessing ? "取消处理" : "取消记忆请求",
        text: isProcessing
            ? "取消后会在当前步骤结束时停止这次处理，本次修改回滚到处理前（不写入记忆），并写入废弃终态记录。确定取消处理吗？"
            : "取消后这条请求立即从队列删除、不再处理，本次记忆操作回滚到处理前，并写入已处理历史的废弃终态记录。确定取消吗？",
        confirmLabel: isProcessing ? "取消处理" : "取消请求",
        confirmKind: "danger",
        onConfirm: () => void runMemoryQueueCancel(target),
    });
}

function memoryFailedErrorHistoryText(item) {
    const history = Array.isArray(item?.error_history) ? item.error_history : [];
    if (!history.length) {
        return String(item?.last_error_text || "").trim() || "没有记录到错误详情。";
    }
    return history.map((entry, index) => {
        const at = formatCompactTime(entry?.at) || String(entry?.at || "");
        if (String(entry?.event || "").trim() === "requeued") {
            const trigger = String(entry?.trigger || "").trim() === "manual" ? "手动重试" : "成功信号自动";
            return `#${index + 1} [${at}] 重新入队（${trigger}）`;
        }
        const category = memoryFailedCategoryLabel(entry);
        const trigger = String(entry?.trigger || "").trim();
        const triggerLabel = trigger === "manual" ? "手动重试后失败" : trigger === "exception" ? "运行时异常" : "处理失败";
        const errorText = String(entry?.error || "").trim() || "（无错误文本）";
        return `#${index + 1} [${at}] ${category} · ${triggerLabel}\n${errorText}`;
    }).join("\n\n");
}

function renderMemoryFailedCard(item) {
    const failedId = String(item?.failed_id || "").trim();
    const categoryLabel = memoryFailedCategoryLabel(item);
    const parkedAt = formatCompactTime(item?.parked_at) || String(item?.parked_at || "");
    const errorText = String(item?.last_error_text || "").trim();
    const requestCount = Array.isArray(item?.request_ids) ? item.request_ids.length : 0;
    const actionBusy = String(S.memoryFailedActionBusy || "").trim();
    const retryDisabled = !S.memoryFailedMutationsEnabled || (actionBusy && actionBusy.endsWith(`:${failedId}`));
    const retryTitle = S.memoryFailedMutationsEnabled
        ? `重试：重新入队尾等待处理（${memoryFailedAutoRetryHint(item)}）`
        : "重试不可用：服务端未启用 G3KU_ENABLE_MEMORY_ADMIN_MUTATIONS";
    return `
        <article class="memory-card memory-card-compact memory-card-failed" data-memory-card="failed" data-memory-detail-open="failed" data-memory-detail-key="${esc(failedId)}" role="button" tabindex="0" aria-label="打开失败记忆详情">
            <div class="memory-card-summary">
                <div class="memory-card-minimal-row">
                    <div class="memory-card-minimal-status">
                        <span class="status-badge" data-status="failed">失败</span>
                        <span class="memory-failed-category" title="${esc(memoryFailedAutoRetryHint(item))}">${esc(categoryLabel)}</span>
                        ${requestCount > 1 ? `<span class="policy-chip neutral">${esc(String(requestCount))} 条</span>` : ""}
                    </div>
                    <div class="memory-card-minimal-trailing">
                        <span class="memory-card-time">${esc(parkedAt || "-")}</span>
                        <button type="button" class="memory-failed-retry-btn" data-memory-failed-retry="${esc(failedId)}" title="${esc(retryTitle)}" aria-label="重试失败记忆 ${esc(failedId)}"${retryDisabled ? " disabled" : ""}>
                            <i data-lucide="rotate-ccw" aria-hidden="true"></i>
                        </button>
                        <span class="memory-card-arrow" aria-hidden="true">›</span>
                    </div>
                </div>
                ${errorText ? `<div class="memory-card-error">${esc(memoryPreviewText(errorText, 120))}</div>` : ""}
            </div>
        </article>
    `;
}

function ensureMemoryRetiredState() {
    if (!S.memoryRetired || typeof S.memoryRetired !== "object") {
        S.memoryRetired = { open: false, q: "", limit: 20, offset: 0, total: 0, items: [], busy: false, error: "", hasMore: false };
    }
    return S.memoryRetired;
}

function ensureMemoryRetiredUi() {
    if (U.memoryRetiredBackdrop && U.memoryRetiredDialog) return;
    const host = U.viewMemory || document.body;
    const backdrop = document.createElement("div");
    backdrop.id = "memory-retired-backdrop";
    backdrop.className = "detail-backdrop";
    backdrop.setAttribute("aria-hidden", "true");
    const dialog = document.createElement("section");
    dialog.id = "memory-retired-dialog";
    dialog.className = "panel detail-drawer memory-retired-dialog";
    dialog.setAttribute("role", "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.setAttribute("aria-hidden", "true");
    dialog.setAttribute("aria-labelledby", "memory-retired-title");
    dialog.tabIndex = -1;
    dialog.innerHTML = `
        <div class="detail-modal-header">
            <div class="memory-retired-head">
                <h2 id="memory-retired-title">归并记忆</h2>
                <p class="subtitle">已从上下文退场的记忆；模型按关键词用 memory_search 取回。</p>
            </div>
            <div class="memory-note-head-actions">
                <button type="button" class="toolbar-btn ghost" data-memory-retired-close data-modal-close>关闭</button>
            </div>
        </div>
        <div class="detail-modal-body">
            <div class="memory-retired-toolbar">
                <input id="memory-retired-search" class="resource-search memory-retired-search-input" type="search" placeholder="搜索正文 / 关键词 / ID" aria-label="搜索归并记忆" />
            </div>
            <div id="memory-retired-status" class="memory-note-preview-status" hidden></div>
            <div id="memory-retired-list" class="memory-retired-list"></div>
            <div class="memory-retired-pager">
                <button type="button" class="toolbar-btn ghost" data-memory-retired-prev>上一页</button>
                <span id="memory-retired-range" class="memory-retired-range"></span>
                <button type="button" class="toolbar-btn ghost" data-memory-retired-next>下一页</button>
            </div>
        </div>
    `;
    host.appendChild(backdrop);
    host.appendChild(dialog);
    U.memoryRetiredBackdrop = backdrop;
    U.memoryRetiredDialog = dialog;
    U.memoryRetiredSearch = dialog.querySelector("#memory-retired-search");
    U.memoryRetiredStatus = dialog.querySelector("#memory-retired-status");
    U.memoryRetiredList = dialog.querySelector("#memory-retired-list");
    U.memoryRetiredRange = dialog.querySelector("#memory-retired-range");
    U.memoryRetiredPrev = dialog.querySelector("[data-memory-retired-prev]");
    U.memoryRetiredNext = dialog.querySelector("[data-memory-retired-next]");
    dialog.querySelector("[data-memory-retired-close]")?.addEventListener("click", () => closeMemoryRetiredBrowser());
    backdrop.addEventListener("click", () => closeMemoryRetiredBrowser());
    U.memoryRetiredSearch?.addEventListener("input", () => {
        const state = ensureMemoryRetiredState();
        state.q = String(U.memoryRetiredSearch.value || "");
        state.offset = 0;
        void loadMemoryRetired();
    });
    U.memoryRetiredPrev?.addEventListener("click", () => {
        const state = ensureMemoryRetiredState();
        state.offset = Math.max(0, state.offset - state.limit);
        void loadMemoryRetired();
    });
    U.memoryRetiredNext?.addEventListener("click", () => {
        const state = ensureMemoryRetiredState();
        if (!state.hasMore) return;
        state.offset += state.limit;
        void loadMemoryRetired();
    });
}

async function openMemoryRetiredBrowser() {
    ensureMemoryRetiredUi();
    const state = ensureMemoryRetiredState();
    state.open = true;
    state.offset = 0;
    renderMemoryRetired();
    await loadMemoryRetired();
}

function closeMemoryRetiredBrowser() {
    const state = ensureMemoryRetiredState();
    state.open = false;
    renderMemoryRetired();
}

async function loadMemoryRetired() {
    const state = ensureMemoryRetiredState();
    const domain = memoryBrowserDomainQuery();
    if (!domain) {
        state.items = [];
        state.total = 0;
        state.hasMore = false;
        state.error = "请先选择会话。";
        state.busy = false;
        renderMemoryRetired();
        return;
    }
    state.busy = true;
    state.error = "";
    renderMemoryRetired();
    try {
        const data = await ApiClient.listRetiredMemories({
            q: state.q,
            limit: state.limit,
            offset: state.offset,
            domain,
        });
        state.items = Array.isArray(data.items) ? data.items : [];
        state.total = Number(data.total || 0);
        state.hasMore = Boolean(data.hasMore);
    } catch (error) {
        state.items = [];
        state.total = 0;
        state.hasMore = false;
        state.error = memoryDomainMissingError(error)
            ? "这个会话还没有归并记忆。"
            : (error?.message || "归并记忆暂时不可读取，请稍后刷新。");
    } finally {
        state.busy = false;
        renderMemoryRetired();
    }
}

function renderMemoryRetired() {
    if (!U.memoryRetiredDialog) return;
    const state = ensureMemoryRetiredState();
    if (U.memoryRetiredSearch && document.activeElement !== U.memoryRetiredSearch) {
        U.memoryRetiredSearch.value = String(state.q || "");
    }
    if (U.memoryRetiredStatus) {
        U.memoryRetiredStatus.textContent = state.busy ? "正在加载归并记忆..." : String(state.error || "");
        U.memoryRetiredStatus.hidden = !(state.busy || state.error);
        U.memoryRetiredStatus.classList.toggle("is-error", Boolean(state.error) && !state.busy);
    }
    if (U.memoryRetiredList) {
        const rows = state.items.map((item) => {
            const keyword = String(item?.keyword || "").trim();
            const retiredAt = String(item?.retired_at || "").trim();
            const meta = [String(item?.memory_id || ""), retiredAt ? retiredAt.slice(0, 16).replace("T", " ") : ""]
                .filter(Boolean)
                .join(" · ");
            return `<article class="memory-retired-row">
                <div class="memory-retired-row-head">
                    <span class="memory-retired-keyword">${esc(keyword || "（还没有关键词）")}</span>
                    <span class="memory-retired-meta">${esc(meta)}</span>
                </div>
                <div class="memory-retired-body">${esc(String(item?.body || ""))}</div>
            </article>`;
        }).join("");
        U.memoryRetiredList.innerHTML = rows || `<div class="memory-retired-empty">${state.busy ? "" : "没有匹配的归并记忆。"}</div>`;
    }
    if (U.memoryRetiredRange) {
        const start = state.total ? state.offset + 1 : 0;
        const end = Math.min(state.offset + state.items.length, state.total);
        U.memoryRetiredRange.textContent = state.total ? `第 ${start}–${end} 条 / 共 ${state.total} 条` : "";
    }
    if (U.memoryRetiredPrev) U.memoryRetiredPrev.disabled = state.busy || state.offset <= 0;
    if (U.memoryRetiredNext) U.memoryRetiredNext.disabled = state.busy || !state.hasMore;
    setDrawerOpen(U.memoryRetiredBackdrop, U.memoryRetiredDialog, Boolean(state.open));
}

