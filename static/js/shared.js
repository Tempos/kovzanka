// 0. I18N HELPER
function akT(key, fallback, params = {}) {
    if (window.Alpine?.store?.("i18n")) {
        void window.Alpine.store("i18n").locale
    }
    const i18n = window.KovzankaI18n
    if (i18n && i18n.ready) {
        const translated = i18n.t(key, params)
        if (translated !== key) return translated
    }
    return String(fallback).replace(/\{(\w+)\}/g, (_, k) =>
        params[k] !== undefined ? String(params[k]) : `{${k}}`,
    )
}

function akLocaleFallback(ukVal, enVal) {
    const lang = window.Alpine?.store?.("i18n")?.locale || window.KovzankaI18n?.locale || "uk"
    return lang === "en" ? enVal : ukVal
}

// 1. FORMATTERS AND DATES
function formatPhone(phone) {
    if (!phone) return "—"
    let cleaned = ("" + phone).replace(/\D/g, "")
    if (cleaned.length === 12 && cleaned.startsWith("380")) { cleaned = cleaned.substring(2) }
    const match = cleaned.match(/^(\d{3})(\d{3})(\d{2})(\d{2})$/)
    return match ? `${match[1]} ${match[2]} ${match[3]} ${match[4]}` : phone
}

function formatTime(isoString) {
    const date = parseServerDate(isoString)
    if (!date) return ""
    return date.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", hour12: false})
}

function parseServerDate(isoString) {
    if (!isoString) return null
    if (/[Zz]|[+-]\d{2}:?\d{2}$/.test(isoString)) {
        const date = new Date(isoString)
        return Number.isNaN(date.getTime()) ? null : date
    }
    const [datePart, timePart] = isoString.split(/[T ]/)
    const [year, month, day] = datePart.split("-").map(Number)
    const [hour = 0, minute = 0, second = 0] = (timePart || "").split(":").map(s => parseFloat(s))
    const date = new Date(Date.UTC(year, month - 1, day, hour, minute, Math.floor(second || 0)))
    return Number.isNaN(date.getTime()) ? null : date
}


// 2. WEBSOCKET & STATUSES
function getWsStatus(wsConnected) {
    return wsConnected ? {
        title: akT("layout.ws_active", "ЗВ'ЯЗОК АКТИВНИЙ (WS)"),
        class: "bg-green-500 animate-pulse",
    } : {
        text: akT("layout.ws_reconnecting", "ПЕРЕПІДКЛЮЧЕННЯ..."),
        class: "bg-amber-500",
    }
}

function createQueueWebSocket({onMessage, onOpen, onClose}) {
    let socket = null

    const connect = () => {
        if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) { return }

        const wsProtocol = window.location.protocol === "https:" ? "wss:" : "ws:"
        const wsUrl = `${wsProtocol}//${window.location.host}/api/ws/queue`
        socket = new WebSocket(wsUrl)

        socket.onopen = () => { if (onOpen) onOpen() }
        socket.onmessage = (event) => {
            if (event.data === "ping") return
            if (onMessage) onMessage(event)
        }
        socket.onerror = (error) => console.error("WebSocket error:", error)
        socket.onclose = () => {
            if (onClose) onClose()
            setTimeout(connect, 2000)
        }
    }

    connect()
    return {get instance() { return socket }}
}


// 3. SIZES AND TIME HELPERS
function parseSizeNum(key) {
    const parts = String(key).split("(")
    return parts[0].trim()
}

function parseSizeCat(key) {
    const lower = String(key).toLowerCase()
    if (lower.includes("хок") || lower.includes("hok")) {
        return `(${akT("layout.size_hockey_short", akLocaleFallback("хок.", "hok."))})`
    }
    if (lower.includes("фіг") || lower.includes("fig")) {
        return `(${akT("layout.size_figure_short", akLocaleFallback("фіг.", "fig."))})`
    }
    const match = String(key).match(/\((.*?)\)/)
    return match ? `(${match[1]})` : ""
}

function formatMs(diffMs) {
    const totalSeconds = Math.floor(diffMs / 1000)
    const minutes = Math.floor(totalSeconds / 60)
    const seconds = totalSeconds % 60
    return `${minutes}:${seconds.toString().padStart(2, "0")}`
}

function formatSizeKey(key) {
    const parts = String(key).split("(")
    if (parts.length < 2) return key
    const num = parts[0].trim()
    const cat = parts[1].replace(")", "").trim().toLowerCase()
    const shortCat = (cat.startsWith("фіг") || cat.startsWith("fig"))
        ? akT("layout.size_figure_short", akLocaleFallback("фіг.", "fig."))
        : ((cat.startsWith("хок") || cat.startsWith("hok"))
            ? akT("layout.size_hockey_short", akLocaleFallback("хок.", "hok."))
            : cat)
    return `${num} (${shortCat})`
}

function formatSizesSummary(sizes, maxChars = 105) {
    if (typeof sizes === "string") {
        try {sizes = JSON.parse(sizes)} catch (e) {sizes = sizes ? [sizes] : []}
    }

    if (!sizes || sizes.length === 0) return "—"

    const counts = {}
    for (const s of sizes) counts[s] = (counts[s] || 0) + 1

    const groupStrs = Object.entries(counts).map(([s, count]) => {
        const formatted = formatSizeKey(s)
        return count > 1 ? `${formatted}×${count}` : `${formatted}`
    })

    let result = ""
    for (const part of groupStrs) {
        const candidate = result ? `${result}, ${part}` : part
        if (candidate.length > maxChars) {
            if (!result) {return part.length > maxChars ? part.substring(0, maxChars - 1) + "…" : part}
            return `${result}…`
        }
        result = candidate
    }
    return result
}

function getEffectiveNow(item, nowMs = Date.now()) {
    const safeNowMs = nowMs < 10000000000 ? nowMs * 1000 : nowMs
    if (item && item.overtime_stopped_at) {
        const stoppedMs = parseServerDate(item.overtime_stopped_at)?.getTime()
        if (stoppedMs) return stoppedMs
    }
    return safeNowMs
}

function getSessionPhase(item, nowMs = Date.now()) {
    if (!item) return null

    // Гарантуємо, що поточний час завжди в мілісекундах
    const safeNowMs = nowMs < 10000000000 ? nowMs * 1000 : nowMs
    const effectiveNow = getEffectiveNow(item, safeNowMs)
    const isFrozen = Boolean(item.overtime_stopped_at)

    if (item.status === "ВИКЛИКАЄТЬСЯ" || item.status === "CALLING") {
        if (!item.called_at) return null
        const calledMs = parseServerDate(item.called_at)?.getTime()
        if (!calledMs) return null
        const deadline = calledMs + 5 * 60 * 1000
        const diff = deadline - safeNowMs
        return {
            phase: "CALLING",
            label: diff > 0
                ? akT("phase.calling_wait", "⏳ На явку")
                : akT("phase.calling_late", "⚠️ Запізнення"),
            time: formatMs(Math.abs(diff)),
            overdue: diff <= 0,
        }
    }

    if ((item.status === "ОБСЛУГОВУЄТЬСЯ" || item.status === "SERVED") && item.session_end) {
        const endMs = parseServerDate(item.session_end)?.getTime()
        if (!endMs) return null
        const lacingWindowMs = 5 * 60 * 1000
        const durationMs = (item.duration_minutes || 60) * 60 * 1000
        const exitLacingStartMs = endMs - lacingWindowMs
        const entryLacingEndMs = exitLacingStartMs - durationMs
        const freezePrefix = isFrozen ? akT("phase.frozen_prefix", "⏸️ ") : ""

        if (item.session_start && effectiveNow < entryLacingEndMs) {
            return {
                phase: "LACING",
                canSkip: true,
                label: `${freezePrefix}${akT("phase.lacing_in", "👟 Перевзування вхід")}`,
                time: formatMs(entryLacingEndMs - effectiveNow),
                overdue: false,
                frozen: isFrozen,
            }
        }

        if (effectiveNow >= exitLacingStartMs && effectiveNow < endMs) {
            return {
                phase: "LACING",
                canSkip: false,
                label: `${freezePrefix}${akT("phase.lacing_out", "👟 Перевзування вихід")}`,
                time: formatMs(endMs - effectiveNow),
                overdue: false,
                frozen: isFrozen,
            }
        }

        const skatingRemainingMs = exitLacingStartMs - effectiveNow
        const totalOverdueMs = effectiveNow - endMs
        const isPastEnd = totalOverdueMs > 0
        const displayMs = isPastEnd ? totalOverdueMs : Math.max(0, skatingRemainingMs)

        return {
            phase: "SKATING",
            canSkip: false,
            label: isFrozen
                ? (!isPastEnd
                    ? akT("phase.frozen_skating", "⏸️ Зупинено")
                    : akT("phase.frozen_overtime", "⏸️ Overtime зафіксовано"))
                : (!isPastEnd
                    ? akT("phase.skating", "⛸️ На льоду")
                    : akT("phase.expired", "Час вийшов!")),
            time: formatMs(displayMs),
            overdue: isPastEnd,
            frozen: isFrozen,
        }
    }
    return null
}

function getRemainingTime(sessionEndIso, item = null, nowMs = Date.now()) {
    const end = parseServerDate(sessionEndIso)
    if (!end) return null
    const refNow = getEffectiveNow(item, nowMs)
    const endMs = end.getTime()

    if (refNow > endMs) {return "+" + formatMs(refNow - endMs)}

    const exitLacingStartMs = endMs - 5 * 60 * 1000
    if (refNow < exitLacingStartMs) {return formatMs(exitLacingStartMs - refNow)}

    return formatMs(endMs - refNow)
}

function getOverdueTime(sessionEndIso, item = null, nowMs = Date.now()) {
    const end = parseServerDate(sessionEndIso)
    if (!end) return null
    const refNow = getEffectiveNow(item, nowMs)
    const diffMs = refNow - end.getTime()
    if (diffMs <= 0) return null
    return formatMs(diffMs)
}

function isOverdue(sessionEndIso, item = null, nowMs = Date.now()) {
    if (!sessionEndIso) return false
    const end = parseServerDate(sessionEndIso)
    const refNow = getEffectiveNow(item, nowMs)
    return end ? (refNow - end.getTime()) > 0 : false
}


// 4. ALPINE.JS MIXINS
function inventoryMixin() {
    return {
        inventory: {},
        inventoryError: false,
        showInventoryModal: false,
        now: Date.now(),
        _nowTimer: null,
        _invTimer: null,

        initInventory() {
            void this.fetchInventory()
            if (this._nowTimer) clearInterval(this._nowTimer)
            if (this._invTimer) clearInterval(this._invTimer)
            this._nowTimer = setInterval(() => { this.now = Date.now() }, 1000)
            this._invTimer = setInterval(() => { if (!document.hidden) { void this.fetchInventory() } }, 5000)
        },

        async fetchInventory() {
            try {
                const res = await fetch("/api/inventory", {cache: "no-store"})
                if (!res.ok) {
                    this.inventoryError = true
                    return
                }
                const rawData = await res.json()
                if (!rawData || typeof rawData !== "object" || Array.isArray(rawData)) {
                    this.inventoryError = true
                    return
                }
                const sortedKeys = Object.keys(rawData).sort((a, b) => a.localeCompare(b, undefined, {
                    numeric: true,
                    sensitivity: "base",
                }))
                const sortedInventory = {}
                sortedKeys.forEach(key => { sortedInventory[key] = rawData[key] })
                this.inventory = sortedInventory
                this.inventoryError = false
            } catch (e) {
                console.error("Помилка завантаження залишків:", e)
                this.inventoryError = true
            }
        },

        formatCountdown(targetTimestamp, currentTime) {
            const nowTime = currentTime !== undefined ? currentTime : this.now
            const target = Number(targetTimestamp)
            if (!target || Number.isNaN(target)) return akT("layout.dash_short", "—")

            const currentSec = nowTime > 10000000000 ? Math.floor(nowTime / 1000) : nowTime
            const targetSec = target > 10000000000 ? Math.floor(target / 1000) : target

            const diff = targetSec - currentSec
            if (diff <= 0) return akT("layout.seconds_short", "{secs} с", { secs: 0 })

            const mins = Math.floor(diff / 60)
            const secs = diff % 60
            return mins > 0
                ? akT("layout.minutes_seconds_short", "{mins} хв {secs} с", {
                    mins,
                    secs: String(secs).padStart(2, "0"),
                })
                : akT("layout.seconds_short", "{secs} с", { secs })
        },
    }
}

function queueMixin() {
    return {
        queue: [], queueLoadError: false, async fetchQueue() {
            try {
                const res = await fetch("/api/queue")
                if (res.ok) {
                    this.queue = await res.json()
                    this.queueLoadError = false
                } else {this.queueLoadError = true}
            } catch (e) {
                console.error("Помилка завантаження черги:", e)
                this.queueLoadError = true
            }
        },
    }
}

function wsSyncMixin() {
    return {
        wsConnected: false, socket: null,

        get wsStatus() { return getWsStatus(this.wsConnected) },

        initWebSocket() {
            const wsWrapper = createQueueWebSocket({
                onOpen: () => {
                    this.wsConnected = true
                    if (typeof this.fetchQueue === "function") void this.fetchQueue()
                    if (typeof this.fetchInventory === "function") void this.fetchInventory()
                }, onMessage: () => {
                    if (typeof this.fetchQueue === "function") void this.fetchQueue()
                    if (typeof this.fetchInventory === "function") void this.fetchInventory()
                }, onClose: () => { this.wsConnected = false },
            })
            this.socket = wsWrapper.instance
        },
    }
}

function scrollTopMixin(threshold = 240) {
    return {
        showScrollTop: false, initScrollTop() {
            const onScroll = () => {this.showScrollTop = window.scrollY > threshold}
            window.addEventListener("scroll", onScroll, {passive: true})
            onScroll()
        }, scrollToTop() {window.scrollTo({top: 0, behavior: "smooth"})},
    }
}

const UA_LOCAL_PHONE_DIGITS = 9

function extractUaLocalPhoneDigits(value) {
    let digits = String(value || "").replace(/\D/g, "")
    if (digits.startsWith("380")) digits = digits.substring(3)
    else if (digits.startsWith("38")) digits = digits.substring(2)
    if (digits.startsWith("0")) digits = digits.substring(1)
    return digits.substring(0, UA_LOCAL_PHONE_DIGITS)
}

function buildUaPhoneMask(digits) {
    const parts = [digits.substring(0, 2), digits.substring(2, 5), digits.substring(5, 7), digits.substring(7, 9)].filter(Boolean)
    return "+380 " + parts.join(" ")
}

function phoneMaskMixin(initialSkipPhone = false) {
    return {
        skipPhone: initialSkipPhone, formattedPhone: initialSkipPhone ? "" : "+380 ", rawDigits: "",

        formatPhoneInput() {
            const digits = extractUaLocalPhoneDigits(this.formattedPhone)
            this.rawDigits = digits
            this.formattedPhone = buildUaPhoneMask(digits)
        },

        toggleSkipPhone(storageKey = null) {
            if (storageKey) localStorage.setItem(storageKey, this.skipPhone)
            this.resetPhoneMask()
        },

        resetPhoneMask() {
            this.formattedPhone = this.skipPhone ? "" : "+380 "
            this.rawDigits = ""
        },
    }
}

function skatePickerMixin() {
    return {
        shoeSizes: [], activeTab: "figure",

        getFilteredInventory() {
            const inv = this.inventory || {}
            const tab = this.activeTab === "hockey" ? "hockey" : "figure"
            const result = {}
            for (const [size, data] of Object.entries(inv)) {
                const lower = String(size).toLowerCase()
                const isHockey = lower.includes("хок") || lower.includes("hok")
                if (tab === "hockey" ? isHockey : !isHockey) {result[size] = data}
            }
            return result
        },

        addSize(size) {
            const entry = this.inventory?.[size]
            const limit = typeof entry?.available === "number" ? entry.available : (entry?.total ?? 0)
            if (limit > 0 && this.getSizeCount(size) < limit) this.shoeSizes.push(size)
        },

        removeSize(size) {
            const idx = this.shoeSizes.lastIndexOf(size)
            if (idx !== -1) this.shoeSizes.splice(idx, 1)
        },

        getSizeCount(size) {return this.shoeSizes.filter(s => s === size).length},

        clearSizes() {this.shoeSizes = []},
    }
}


// 5. DEVICE DETECTION
function detectDeviceType() {
    const ua = navigator.userAgent || ""
    const uaDataMobile = navigator.userAgentData && typeof navigator.userAgentData.mobile === "boolean" ? navigator.userAgentData.mobile : null

    const isIPhone = /iPhone|iPod/i.test(ua)
    const isIPad = /iPad/i.test(ua) || (/Macintosh/i.test(ua) && (navigator.maxTouchPoints || 0) > 1)
    const isAndroid = /Android/i.test(ua)
    const isAndroidPhone = isAndroid && /Mobile/i.test(ua)
    const isAndroidTablet = isAndroid && !/Mobile/i.test(ua)

    if (isIPhone || isAndroidPhone || uaDataMobile === true) return "phone"
    if (isIPad || isAndroidTablet) return "tablet"

    const hasCoarseTouch = typeof window.matchMedia === "function" && window.matchMedia("(hover: none) and (pointer: coarse)").matches

    if (hasCoarseTouch) {
        const sw = window.screen && window.screen.width ? window.screen.width : window.innerWidth
        const sh = window.screen && window.screen.height ? window.screen.height : window.innerHeight
        const minSide = Math.min(sw, sh)
        return minSide < 600 ? "phone" : "tablet"
    }

    return "desktop"
}

function applyDeviceClass() {
    const device = detectDeviceType()
    const root = document.documentElement
    if (!root) return device

    root.classList.remove("ak-device-phone", "ak-device-tablet", "ak-device-desktop")
    root.classList.add(`ak-device-${device}`)
    root.dataset.akDevice = device
    return device
}

if (typeof window !== "undefined") {
    applyDeviceClass()
    window.addEventListener("resize", applyDeviceClass, {passive: true})
    window.addEventListener("orientationchange", applyDeviceClass, {passive: true})
}

// --- PAGINATION HELPERS ---
function getTotalPages(totalItems, pageSize = 10) {
    const total = Number(totalItems) || 0
    const size = Number(pageSize) || 10
    return Math.max(1, Math.ceil(total / size))
}

function clampPage(page, totalPages) {
    const total = Math.max(1, Number(totalPages) || 1)
    return Math.min(Math.max(1, Number(page) || 1), total)
}

function getPageSlice(items, page, pageSize = 10) {
    const list = Array.isArray(items) ? items : []
    const size = Number(pageSize) || 10
    const totalPages = getTotalPages(list.length, size)
    const current = clampPage(page, totalPages)
    const start = (current - 1) * size
    return list.slice(start, start + size)
}

function getPageRangeLabel(totalItems, page, pageSize = 10) {
    const total = Number(totalItems) || 0
    if (total === 0) return "0 із 0"
    const size = Number(pageSize) || 10
    const totalPages = getTotalPages(total, size)
    const current = clampPage(page, totalPages)
    const from = (current - 1) * size + 1
    const to = Math.min(total, current * size)
    return `${from}–${to} із ${total}`
}

function getVisiblePages(currentPage, totalPages, maxButtons = 7) {
    const total = Math.max(1, Number(totalPages) || 1)
    const current = clampPage(currentPage, total)
    if (total <= maxButtons) {
        return Array.from({length: total}, (_, i) => i + 1)
    }
    const pages = [1]
    const left = Math.max(2, current - 1)
    const right = Math.min(total - 1, current + 1)
    if (left > 2) pages.push("...")
    for (let p = left; p <= right; p++) pages.push(p)
    if (right < total - 1) pages.push("...")
    pages.push(total)
    return pages
}