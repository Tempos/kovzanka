function statsApp() {
    return {
        ...inventoryMixin(), ...wsSyncMixin(), ...scrollTopMixin(),

        // --- STATE ---
        period: "today",
        specificDate: "", // "YYYY-MM-DD"
        dateFrom: "",     // "YYYY-MM-DD"
        dateTo: "",       // "YYYY-MM-DD"
        metricMode: "guests", // "guests" | "tickets"
        showAllSizeAnalysis: false,
        loading: false,
        customDateOpen: false,
        statsRequestSeq: 0,
        lastUpdatedLabel: "",
        error: "",

        // Size analysis pagination
        sizeAnalysisPage: 1,
        sizeAnalysisPageSize: 10,

        // Tickets filter & pagination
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
                avg_overdue_minutes: 0,
                avg_ticket_cycle_minutes: 0,
                median_ticket_cycle_minutes: 0,
                ticket_cycle_sample_count: 0,
                status_counts: {waiting: 0, calling: 0, served: 0, returned: 0, cancelled: 0},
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

        // --- LIFECYCLE & WS ---
        get wsStatus() { return getWsStatus(this.wsConnected) },

        async init() {
            this.initScrollTop()
            if (typeof this.fetchInventory === "function") { await this.fetchInventory() }
            await this.fetchStats("today")
            this.initWebSocket()
        },

        // --- DATE & PERIOD FILTERS ---
        get hasCustomDateFilter() {return Boolean(this.specificDate || this.dateFrom || this.dateTo)},
        get hasRangeDateFilter() { return Boolean(this.dateFrom || this.dateTo) },
        get effectiveDateRange() {
            if (this.specificDate) {return {from: this.specificDate, to: this.specificDate}}
            return {from: this.dateFrom || "", to: this.dateTo || ""}
        },
        get isHourlyChart() {
            if (!this.hasCustomDateFilter) { return this.period === "today" }
            if (this.specificDate) { return true }
            return Boolean(this.dateFrom && this.dateTo && this.dateFrom === this.dateTo)
        },
        get isMultiYearChart() {
            if (this.period === "all" && !this.hasCustomDateFilter) { return true }
            const range = this.effectiveDateRange
            if (range.from && range.to && range.from.slice(0, 4) !== range.to.slice(0, 4)) {return true}
            const years = new Set()
            for (const pt of (this.stats?.series || [])) {
                if (!pt || typeof pt !== "object") continue
                const rawYear = pt.year
                    ?? (typeof pt.date === "string" ? pt.date.slice(0, 4) : null)
                    ?? (typeof pt.iso_date === "string" ? pt.iso_date.slice(0, 4) : null)
                if (rawYear && /^\d{4}$/.test(String(rawYear))) {years.add(String(rawYear))}
            }
            return years.size > 1
        },

        toggleCustomDatePanel() {this.customDateOpen = !this.customDateOpen},
        selectPresetPeriod(preset) {
            this.specificDate = ""
            this.dateFrom = ""
            this.dateTo = ""
            this.customDateOpen = false
            void this.fetchStats(preset, {manual: true})
        },

        onSpecificDateChange() {
            if (this.specificDate) {
                this.dateFrom = ""
                this.dateTo = ""
                this.customDateOpen = true
            }
            this.currentPage = 1
            this.sizeAnalysisPage = 1
            void this.fetchStats(this.period, {manual: true})
        },

        onDateRangeChange() {
            if (this.dateFrom && this.dateTo && this.dateFrom > this.dateTo) {
                const tmp = this.dateFrom
                this.dateFrom = this.dateTo
                this.dateTo = tmp
            }
            if (this.dateFrom || this.dateTo) {this.specificDate = ""}
            this.currentPage = 1
            this.sizeAnalysisPage = 1
            void this.fetchStats(this.period, {manual: true})
        },

        clearSpecificDate() {
            this.specificDate = ""
            this.currentPage = 1
            this.sizeAnalysisPage = 1
            void this.fetchStats(this.period, {manual: true})
        },

        clearDateRange() {
            this.dateFrom = ""
            this.dateTo = ""
            this.currentPage = 1
            this.sizeAnalysisPage = 1
            void this.fetchStats(this.period, {manual: true})
        },

        clearDateFilter() {
            this.specificDate = ""
            this.dateFrom = ""
            this.dateTo = ""
            this.customDateOpen = false
            this.currentPage = 1
            this.sizeAnalysisPage = 1
            void this.fetchStats(this.period, {manual: true})
        },

        extractSeriesIsoDate(point) {
            if (!point || typeof point !== "object") return null

            const explicitYear = (point.year && /^\d{4}$/.test(String(point.year).trim())) ? String(point.year).trim() : null
            const candidates = [point.date, point.iso_date, point.day, point.label]
            for (const raw of candidates) {
                if (!raw) continue
                const str = String(raw).trim()

                const isoMatch = str.match(/^(\d{4}-\d{2}-\d{2})/)
                if (isoMatch) return isoMatch[1]

                const dmyFullMatch = str.match(/^(\d{2})\.(\d{2})\.(\d{4})$/)
                if (dmyFullMatch) {
                    const [, day, month, year] = dmyFullMatch
                    return `${year}-${month}-${day}`
                }

                const dmMatch = str.match(/^(\d{2})\.(\d{2})$/)
                if (dmMatch) {
                    const [, day, month] = dmMatch
                    const year = explicitYear || (!this.isMultiYearChart ? this.inferYearForMonthDay(month, day) : null)
                    if (!year) return null
                    return `${year}-${month}-${day}`
                }
            }
            return null
        },

        inferYearForMonthDay(monthStr, dayStr) {
            const now = new Date()
            const month = Number(monthStr)
            const day = Number(dayStr)
            let year = now.getFullYear()
            const candidate = new Date(year, month - 1, day)
            if (candidate.getTime() - now.getTime() > 14 * 24 * 60 * 60 * 1000) {year -= 1}
            return String(year)
        },

        onSeriesBarClick(point) {
            if (this.isHourlyChart) return
            const isoDate = this.extractSeriesIsoDate(point)
            if (!isoDate) return

            this.specificDate = isoDate
            this.dateFrom = ""
            this.dateTo = ""
            this.customDateOpen = true
            this.currentPage = 1
            this.sizeAnalysisPage = 1
            void this.fetchStats(this.period, {manual: true})
        },

        parseTicketIsoDate(createdAtStr) {
            if (!createdAtStr) return null
            if (/^\d{4}-\d{2}-\d{2}/.test(createdAtStr)) {return createdAtStr.slice(0, 10)}
            const fullMatch = String(createdAtStr).match(/^(\d{2})\.(\d{2})\.(\d{4})/)
            if (fullMatch) {
                const [, day, month, year] = fullMatch
                return `${year}-${month}-${day}`
            }
            const match = String(createdAtStr).match(/^(\d{2})\.(\d{2})/)
            if (!match) return null
            const [, day, month] = match
            const year = this.inferYearForMonthDay(month, day)
            return `${year}-${month}-${day}`
        },

        // --- DATA FETCHING ---
        async fetchStats(selectedPeriod = this.period, {manual = false} = {}) {
            const periodChanged = selectedPeriod !== this.period
            this.period = selectedPeriod
            if (periodChanged) {
                this.currentPage = 1
                this.sizeAnalysisPage = 1
            }
            const seq = ++this.statsRequestSeq
            this.loading = true
            this.error = ""
            const startedAt = Date.now()
            try {
                const range = this.effectiveDateRange
                const params = new URLSearchParams({period: this.hasCustomDateFilter ? "all" : this.period})
                if (range.from) params.set("date_from", range.from)
                if (range.to) params.set("date_to", range.to)

                const [res] = await Promise.all([fetch(`/api/stats?${params.toString()}`), typeof this.fetchInventory === "function" ? this.fetchInventory() : Promise.resolve()])
                if (seq !== this.statsRequestSeq) return

                if (!res.ok) {
                    this.error = `Не вдалося завантажити статистику (${res.status})`
                    return
                }
                const data = await res.json()
                if (seq !== this.statsRequestSeq) return

                const activeStatuses = new Set(["ЧЕКАЄ", "ВИКЛИКАЄТЬСЯ", "ОБСЛУГОВУЄТЬСЯ", "WAITING", "CALLING", "SERVED"])
                const normalizedTickets = Array.isArray(data.tickets) ? data.tickets.map(t => ({
                    ...t, is_stopped: Boolean(t.is_stopped) && activeStatuses.has(t.status),
                })) : []
                this.stats = {
                    ...this.stats, ...data, tickets: normalizedTickets, extra: {
                        ...this.stats.extra, ...(data.extra || {}),
                        size_analysis: Array.isArray(data.extra?.size_analysis) ? data.extra.size_analysis : [],
                        status_counts: {...this.stats.extra.status_counts, ...((data.extra && data.extra.status_counts) || {})},
                    },
                }
                if (this.currentPage > this.totalPages) { this.currentPage = this.totalPages }
                if (this.sizeAnalysisPage > this.sizeAnalysisTotalPages) { this.sizeAnalysisPage = this.sizeAnalysisTotalPages }
                const now = new Date()
                this.lastUpdatedLabel = now.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false})
            } catch (e) {
                if (seq !== this.statsRequestSeq) return
                console.error("Помилка завантаження статистики:", e)
                this.error = "Помилка мережі при завантаженні статистики"
            } finally {
                if (seq === this.statsRequestSeq) {
                    if (manual) {
                        const elapsed = Date.now() - startedAt
                        if (elapsed < 250) { await new Promise(resolve => setTimeout(resolve, 250 - elapsed)) }
                    }
                    if (seq === this.statsRequestSeq) {this.loading = false}
                }
            }
        },

        // --- CHARTS & SERIES ---
        get maxSeriesValue() {
            if (!this.stats.series || this.stats.series.length === 0) return 1
            const vals = this.stats.series.map(p => this.seriesValue(p))
            return Math.max(1, ...vals)
        },

        get categoryGradient() { return this.buildConicGradient(this.stats.category_breakdown) },
        get durationGradient() { return this.buildConicGradient(this.stats.duration_breakdown) },
        get categorySlices() { return this.buildPieSlices(this.stats.category_breakdown) },
        get durationSlices() { return this.buildPieSlices(this.stats.duration_breakdown) },

        seriesValue(point) { return this.metricMode === "tickets" ? (point.tickets || 0) : (point.guests || 0) },

        barHeightPercent(point) {
            const val = this.seriesValue(point)
            if (val <= 0) return 0
            return Math.max(4, Math.round((val / this.maxSeriesValue) * 100))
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

        buildPieSlices(segments) {
            const list = Array.isArray(segments) ? segments : []
            const total = list.reduce((acc, s) => acc + (Number(s.value) || 0), 0)
            if (total <= 0) {return [{label: "Немає даних", value: 0, percent: 100, color: "#e2e8f0", isEmpty: true}]}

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

        // --- SIZE & SHORTAGE ANALYSIS ---
        get waitingShortageSizes() {
            const waitingStatuses = new Set(["ЧЕКАЄ", "ВИКЛИКАЄТЬСЯ", "CALLING", "WAITING"])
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
                    if (!labelByToken[token]) {labelByToken[token] = typeof formatSizeKey === "function" ? formatSizeKey(sz) : String(sz)}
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
                    return {...item, waiting_count: waitingCount, missing_count: missingCount, available}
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

        get sizeAnalysisTotalPages() { return getTotalPages(this.visibleSizeAnalysisRows.length, this.sizeAnalysisPageSize) },
        get paginatedSizeAnalysisRows() { return getPageSlice(this.visibleSizeAnalysisRows, this.sizeAnalysisPage, this.sizeAnalysisPageSize) },
        get sizeAnalysisRangeLabel() { return getPageRangeLabel(this.visibleSizeAnalysisRows.length, this.sizeAnalysisPage, this.sizeAnalysisPageSize) },
        get sizeAnalysisVisiblePages() { return getVisiblePages(this.sizeAnalysisPage, this.sizeAnalysisTotalPages) },

        normalizeSizeToken(rawSize) {
            const str = String(rawSize || "").trim()
            if (!str) return ""
            const formatted = typeof formatSizeKey === "function" ? formatSizeKey(str) : str
            const num = typeof parseSizeNum === "function" ? parseSizeNum(formatted) : formatted
            const cat = typeof parseSizeCat === "function" ? parseSizeCat(formatted).replace(/[()]/g, "").trim().toLowerCase() : ""
            const shortCat = cat ? cat.slice(0, 3) : ""
            return shortCat ? `${num}|${shortCat}` : `${num}|`
        },

        resolveInventoryEntry(rawSize) {
            const inv = this.inventory || {}
            const targetToken = this.normalizeSizeToken(rawSize)
            if (!targetToken) return null

            for (const [invKey, invVal] of Object.entries(inv)) {
                if (this.normalizeSizeToken(invKey) === targetToken) {return {key: invKey, data: invVal || {}}}
            }
            return null
        },

        toggleSizeAnalysisMode() {
            this.showAllSizeAnalysis = !this.showAllSizeAnalysis
            this.sizeAnalysisPage = 1
        },

        onSizeAnalysisPageSizeChange() { this.sizeAnalysisPage = 1 },

        goToSizeAnalysisPage(p) {
            if (typeof p !== "number") return
            this.sizeAnalysisPage = Math.min(Math.max(1, p), this.sizeAnalysisTotalPages)
        },

        // --- TICKETS TABLE ---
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
            } else if (this.ticketStatusFilter === "issues") {list = list.filter(t => Boolean(t.issue_status))}

            const range = this.effectiveDateRange
            if (range.from || range.to) {
                list = list.filter(t => {
                    const isoDate = t.created_iso || this.parseTicketIsoDate(t.created_at)
                    if (!isoDate) return false
                    if (range.from && isoDate < range.from) return false
                    return !(range.to && isoDate > range.to);
                })
            }

            const q = (this.ticketSearch || "").trim().toLowerCase()
            if (!q) return list

            return list.filter(t => {
                if (String(t.ticket_number).includes(q)) return true
                if (t.phone && String(t.phone).toLowerCase().includes(q)) return true
                if (typeof formatPhone === "function" && t.phone && formatPhone(t.phone).toLowerCase().includes(q)) return true
                if (t.comment && String(t.comment).toLowerCase().includes(q)) return true
                if (t.issue_note && String(t.issue_note).toLowerCase().includes(q)) return true
                return Array.isArray(t.shoe_sizes) && t.shoe_sizes.some(sz => String(sz).toLowerCase().includes(q))
            })
        },

        get totalPages() { return getTotalPages(this.filteredTickets.length, this.pageSize) },
        get paginatedTickets() { return getPageSlice(this.filteredTickets, this.currentPage, this.pageSize) },
        get paginationRangeLabel() { return getPageRangeLabel(this.filteredTickets.length, this.currentPage, this.pageSize) },
        get visiblePages() { return getVisiblePages(this.currentPage, this.totalPages) },

        setTicketFilter(flt) {
            this.ticketStatusFilter = flt
            this.currentPage = 1
        },

        onTicketSearchInput() { this.currentPage = 1 },
        onPageSizeChange() { this.currentPage = 1 },

        goToPage(p) {
            if (typeof p !== "number") return
            this.currentPage = Math.min(Math.max(1, p), this.totalPages)
        },
    }
}