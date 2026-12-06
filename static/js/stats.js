function statsApp() {
    return {
        ...inventoryMixin(),
        ...wsSyncMixin(),
        ...scrollTopMixin(),

        period: "today",
        metricMode: "guests", // "guests" | "tickets"
        showAllSizeAnalysis: false,
        loading: false,
        lastUpdatedLabel: "",
        error: "",

        // Pagination for size analysis table
        sizeAnalysisPage: 1,
        sizeAnalysisPageSize: 10,

        // Pagination & filters for ticket list
        ticketSearch: "",
        ticketStatusFilter: "all", // "all" | "active" | "overdue" | "returned" | "cancelled" | "issues"
        currentPage: 1,
        pageSize: 10,

        stats: {
            period: "today",
            kpis: {
                tickets_count: 0,
                guests_count: 0,
                returned_count: 0,
                cancelled_count: 0,
                completion_rate: 0,
                active_count: 0,
                avg_duration_minutes: 0,
                issue_count: 0,
                stopped_count: 0,
                total_stock: 0,
                total_maintenance: 0,
            },
            series: [],
            category_breakdown: [],
            duration_breakdown: [],
            top_sizes: [],
            tickets: [],
            extra: {
                overdue_count: 0,
                overdue_guests: 0,
                avg_wait_to_ice_minutes: 0,
                median_wait_to_ice_minutes: 0,
                wait_sample_count: 0,
                avg_wait_to_call_minutes: 0,
                avg_call_to_ice_minutes: 0,
                avg_actual_session_minutes: 0,
                avg_ticket_cycle_minutes: 0,
                median_ticket_cycle_minutes: 0,
                ticket_cycle_sample_count: 0,
                status_counts: {
                    waiting: 0,
                    calling: 0,
                    served: 0,
                    returned: 0,
                    cancelled: 0,
                },
                warning_count: 0,
                danger_count: 0,
                telegram_linked_count: 0,
                telegram_linked_rate: 0,
                reminder_sent_count: 0,
                with_phone_count: 0,
                with_comment_count: 0,
                avg_group_size: 0,
                usable_stock: 0,
                live_available_stock: 0,
                maintenance_rate: 0,
                unmatched_sizes: [],
                busy_sizes: [],
                size_analysis: [],
            },
        },

        normalizeSizeToken(rawSize) {
            const str = String(rawSize || "").trim()
            if (!str) return ""
            const formatted = typeof formatSizeKey === "function" ? formatSizeKey(str) : str
            const num = typeof parseSizeNum === "function" ? parseSizeNum(formatted) : formatted
            const cat = typeof parseSizeCat === "function"
                ? parseSizeCat(formatted).replace(/[()]/g, "").trim().toLowerCase()
                : ""
            const shortCat = cat ? cat.slice(0, 3) : ""
            return shortCat ? `${num}|${shortCat}` : `${num}|`
        },

        resolveInventoryEntry(rawSize) {
            const inv = this.inventory || {}
            const targetToken = this.normalizeSizeToken(rawSize)
            if (!targetToken) return null

            for (const [invKey, invVal] of Object.entries(inv)) {
                if (this.normalizeSizeToken(invKey) === targetToken) { return {key: invKey, data: invVal || {}} }
            }
            return null
        },

        get waitingShortageSizes() {
            const waitingStatuses = new Set(["ЧЕКАЄ", "WAITING", "ВИКЛИКАЄТЬСЯ", "CALLING"])
            const tickets = Array.isArray(this.stats?.tickets) ? this.stats.tickets : []
            const busyList = Array.isArray(this.stats?.extra?.busy_sizes) ? this.stats.extra.busy_sizes : []

            // Count requested pairs per size across waiting tickets
            const demandByToken = {}
            const labelByToken = {}
            for (const t of tickets) {
                if (!t || !waitingStatuses.has(t.status) || !Array.isArray(t.shoe_sizes)) continue
                for (const sz of t.shoe_sizes) {
                    const token = this.normalizeSizeToken(sz)
                    if (!token) continue
                    demandByToken[token] = (demandByToken[token] || 0) + 1
                    if (!labelByToken[token]) {
                        labelByToken[token] = typeof formatSizeKey === "function" ? formatSizeKey(sz) : String(sz)
                    }
                }
            }

            const hasLiveInventory = this.inventory && Object.keys(this.inventory).length > 0
            if (hasLiveInventory) {
                const shortages = []
                for (const [token, waitingCount] of Object.entries(demandByToken)) {
                    if (waitingCount <= 0) continue
                    const resolved = this.resolveInventoryEntry(labelByToken[token])
                    const available = Number(resolved?.data?.available ?? 0)
                    const missingCount = Math.max(0, waitingCount - available)
                    if (missingCount > 0) {
                        const busyMatch = busyList.find(b => this.normalizeSizeToken(b.size) === token)
                        shortages.push({
                            size: resolved?.key || labelByToken[token],
                            waiting_count: waitingCount,
                            missing_count: missingCount,
                            in_use: Number(resolved?.data?.in_use ?? busyMatch?.in_use ?? 0),
                            overdue_pairs: Number(busyMatch?.overdue_pairs ?? 0),
                            available,
                        })
                    }
                }
                return shortages
            }

            // Fallback if live inventory hasn't loaded yet
            return busyList
                .map((item) => {
                    if (!item) return null
                    const token = this.normalizeSizeToken(item.size)
                    const waitingCount = demandByToken[token] ?? Number(item.waiting_count ?? item.in_queue ?? 0)
                    const available = Number(item.available ?? 0)
                    const missingCount = Math.max(0, waitingCount - available)
                    if (waitingCount <= 0 || missingCount <= 0) return null
                    return {
                        ...item,
                        waiting_count: waitingCount,
                        missing_count: missingCount,
                        available,
                    }
                })
                .filter(Boolean)
        },

        // Sizes that warrant attention for buying/restocking or fixing maintenance bottlenecks
        get deficitCandidates() {
            const list = Array.isArray(this.stats?.extra?.size_analysis) ? this.stats.extra.size_analysis : []
            return list.filter(r => r.priority === "high" || r.priority === "medium")
        },
        get visibleSizeAnalysisRows() {
            const list = Array.isArray(this.stats?.extra?.size_analysis) ? this.stats.extra.size_analysis : []
            if (this.showAllSizeAnalysis) return list
            return list.filter(r => r.demand_count > 0 || r.queue_shortage > 0 || r.priority === "high" || r.priority === "medium")
        },
        toggleSizeAnalysisMode() {
            this.showAllSizeAnalysis = !this.showAllSizeAnalysis
            this.sizeAnalysisPage = 1
        },
        onSizeAnalysisPageSizeChange() {this.sizeAnalysisPage = 1},
        get sizeAnalysisTotalPages() {
            const total = this.visibleSizeAnalysisRows.length
            const size = Number(this.sizeAnalysisPageSize) || 10
            return Math.max(1, Math.ceil(total / size))
        },
        get paginatedSizeAnalysisRows() {
            const size = Number(this.sizeAnalysisPageSize) || 10
            const page = Math.min(Math.max(1, this.sizeAnalysisPage), this.sizeAnalysisTotalPages)
            const start = (page - 1) * size
            return this.visibleSizeAnalysisRows.slice(start, start + size)
        },
        get sizeAnalysisRangeLabel() {
            const total = this.visibleSizeAnalysisRows.length
            if (total === 0) return "0 із 0"
            const size = Number(this.sizeAnalysisPageSize) || 10
            const page = Math.min(Math.max(1, this.sizeAnalysisPage), this.sizeAnalysisTotalPages)
            const from = (page - 1) * size + 1
            const to = Math.min(total, page * size)
            return `${from}–${to} із ${total}`
        },
        get sizeAnalysisVisiblePages() {
            const total = this.sizeAnalysisTotalPages
            const current = Math.min(Math.max(1, this.sizeAnalysisPage), total)
            if (total <= 7) {return Array.from({length: total}, (_, i) => i + 1)}
            const pages = [1]
            const left = Math.max(2, current - 1)
            const right = Math.min(total - 1, current + 1)
            if (left > 2) pages.push("...")
            for (let p = left; p <= right; p++) pages.push(p)
            if (right < total - 1) pages.push("...")
            pages.push(total)
            return pages
        },

        goToSizeAnalysisPage(p) {
            if (typeof p !== "number") return
            this.sizeAnalysisPage = Math.min(Math.max(1, p), this.sizeAnalysisTotalPages)
        },

        buildConicGradient(segments) {
            const list = Array.isArray(segments) ? segments : []
            const total = list.reduce((acc, s) => acc + (Number(s.value) || 0), 0)
            if (total <= 0) { return "conic-gradient(#475569 0% 100%)" }

            let current = 0
            const parts = []
            for (const s of list) {
                const val = Number(s.value) || 0
                if (val <= 0) continue
                const start = current
                const end = current + (val / total) * 100
                parts.push(`${s.color || "#3b82f6"} ${start.toFixed(2)}% ${end.toFixed(2)}%`)
                current = end
            }
            return parts.length > 0 ? `conic-gradient(${parts.join(", ")})` : "conic-gradient(#475569 0% 100%)"
        },

        get categoryGradient() { return this.buildConicGradient(this.stats.category_breakdown) },
        get durationGradient() { return this.buildConicGradient(this.stats.duration_breakdown) },

        async fetchStats(selectedPeriod = this.period, {manual = false} = {}) {
            const periodChanged = selectedPeriod !== this.period
            this.period = selectedPeriod
            if (periodChanged) {
                this.currentPage = 1
                this.sizeAnalysisPage = 1
            }
            this.loading = true
            this.error = ""
            const startedAt = Date.now()
            try {
                const [res] = await Promise.all([
                    fetch(`/api/stats?period=${encodeURIComponent(this.period)}`),
                    typeof this.fetchInventory === "function" ? this.fetchInventory() : Promise.resolve(),
                ])
                if (!res.ok) {
                    this.error = `Не вдалося завантажити статистику (${res.status})`
                    return
                }
                const data = await res.json()
                const activeStatuses = new Set(["ЧЕКАЄ", "ВИКЛИКАЄТЬСЯ", "ОБСЛУГОВУЄТЬСЯ", "WAITING", "CALLING", "SERVED"])
                const normalizedTickets = Array.isArray(data.tickets)
                    ? data.tickets.map(t => ({
                        ...t,
                        is_stopped: Boolean(t.is_stopped) && activeStatuses.has(t.status),
                    }))
                    : []
                this.stats = {
                    ...this.stats,
                    ...data,
                    tickets: normalizedTickets,
                    extra: {
                        ...this.stats.extra,
                        ...(data.extra || {}),
                        size_analysis: Array.isArray(data.extra?.size_analysis) ? data.extra.size_analysis : [],
                        status_counts: {
                            ...this.stats.extra.status_counts,
                            ...((data.extra && data.extra.status_counts) || {}),
                        },
                    },
                }
                if (this.currentPage > this.totalPages) { this.currentPage = this.totalPages }
                if (this.sizeAnalysisPage > this.sizeAnalysisTotalPages) { this.sizeAnalysisPage = this.sizeAnalysisTotalPages }
                const now = new Date()
                this.lastUpdatedLabel = now.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false})
            } catch (e) {
                console.error("Помилка завантаження статистики:", e)
                this.error = "Помилка мережі при завантаженні статистики"
            } finally {
                if (manual) {
                    const elapsed = Date.now() - startedAt
                    if (elapsed < 250) { await new Promise(resolve => setTimeout(resolve, 250 - elapsed)) }
                }
                this.loading = false
            }
        },

        seriesValue(point) { return this.metricMode === "tickets" ? (point.tickets || 0) : (point.guests || 0) },

        get maxSeriesValue() {
            if (!this.stats.series || this.stats.series.length === 0) return 1
            const vals = this.stats.series.map(p => this.seriesValue(p))
            return Math.max(1, ...vals)
        },

        barHeightPercent(point) {
            const val = this.seriesValue(point)
            if (val <= 0) return 0
            return Math.max(4, Math.round((val / this.maxSeriesValue) * 100))
        },

        buildPieSlices(segments) {
            const list = Array.isArray(segments) ? segments : []
            const total = list.reduce((acc, s) => acc + (Number(s.value) || 0), 0)
            if (total <= 0) {
                return [{
                    label: "Немає даних",
                    value: 0,
                    percent: 100,
                    color: "#e2e8f0",
                    isEmpty: true,
                }]
            }

            let cumulative = 0
            const r = 15.91549430918954 // circumference = 100 in SVG viewBox 0..36
            const circumference = 2 * Math.PI * r

            return list
                .filter(s => (Number(s.value) || 0) > 0)
                .map(s => {
                    const val = Number(s.value) || 0
                    const pct = (val / total) * 100
                    const dashArray = `${(pct / 100) * circumference} ${circumference}`
                    const dashOffset = -((cumulative / 100) * circumference)
                    cumulative += pct
                    return {
                        label: s.label,
                        value: val,
                        percent: Math.round(pct * 10) / 10,
                        color: s.color || "#3b82f6",
                        dashArray,
                        dashOffset,
                        isEmpty: false,
                    }
                })
        },

        get categorySlices() { return this.buildPieSlices(this.stats.category_breakdown) },
        get durationSlices() { return this.buildPieSlices(this.stats.duration_breakdown) },

        setTicketFilter(flt) {
            this.ticketStatusFilter = flt;
            this.currentPage = 1
        },
        onTicketSearchInput() { this.currentPage = 1 },
        onPageSizeChange() { this.currentPage = 1 },

        get filteredTickets() {
            let list = Array.isArray(this.stats.tickets) ? this.stats.tickets : []

            if (this.ticketStatusFilter === "active") {
                list = list.filter(t => ["ЧЕКАЄ", "ВИКЛИКАЄТЬСЯ", "ОБСЛУГОВУЄТЬСЯ", "WAITING", "CALLING", "SERVED"].includes(t.status))
            } else if (this.ticketStatusFilter === "overdue") {
                list = list.filter(t => t.is_overdue)
            } else if (this.ticketStatusFilter === "returned") {
                list = list.filter(t => t.status === "ПОВЕРНЕНО" || t.status === "RETURNED")
            } else if (this.ticketStatusFilter === "cancelled") {
                list = list.filter(t => t.status === "СКАСОВАНО" || t.status === "CANCELLED")
            } else if (this.ticketStatusFilter === "issues") {
                list = list.filter(t => Boolean(t.issue_status))
            }

            const q = (this.ticketSearch || "").trim().toLowerCase()
            if (!q) return list

            return list.filter(t => {
                if (String(t.ticket_number).includes(q)) return true
                if (t.phone && String(t.phone).toLowerCase().includes(q)) return true
                if (typeof formatPhone === "function" && t.phone && formatPhone(t.phone).toLowerCase().includes(q)) return true
                if (t.comment && String(t.comment).toLowerCase().includes(q)) return true
                if (t.issue_note && String(t.issue_note).toLowerCase().includes(q)) return true
                if (Array.isArray(t.shoe_sizes) && t.shoe_sizes.some(sz => String(sz).toLowerCase().includes(q))) return true
                return false
            })
        },

        get totalPages() {
            const total = this.filteredTickets.length
            const size = Number(this.pageSize) || 10
            return Math.max(1, Math.ceil(total / size))
        },

        get paginatedTickets() {
            const size = Number(this.pageSize) || 10
            const page = Math.min(Math.max(1, this.currentPage), this.totalPages)
            const start = (page - 1) * size
            return this.filteredTickets.slice(start, start + size)
        },

        get paginationRangeLabel() {
            const total = this.filteredTickets.length
            if (total === 0) return "0 із 0"
            const size = Number(this.pageSize) || 10
            const page = Math.min(Math.max(1, this.currentPage), this.totalPages)
            const from = (page - 1) * size + 1
            const to = Math.min(total, page * size)
            return `${from}–${to} із ${total}`
        },

        get visiblePages() {
            const total = this.totalPages
            const current = Math.min(Math.max(1, this.currentPage), total)
            if (total <= 7) {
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
        },

        goToPage(p) {
            if (typeof p !== "number") return
            this.currentPage = Math.min(Math.max(1, p), this.totalPages)
        },

        get wsStatus() { return getWsStatus(this.wsConnected) },

        async init() {
            this.initScrollTop()
            if (typeof this.fetchInventory === "function") { await this.fetchInventory() }
            await this.fetchStats("today")
            this.initWebSocket()
        },
    }
}