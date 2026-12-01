function statsApp() {
    return {
        ...wsSyncMixin(),

        period: "today",
        metricMode: "guests", // "guests" | "tickets"
        loading: false,
        lastUpdatedLabel: "",
        error: "",

        // Pagination & filters for ticket list
        ticketSearch: "",
        ticketStatusFilter: "all", // "all" | "active" | "overdue" | "returned" | "cancelled" | "issues"
        currentPage: 1,
        pageSize: 15,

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
                total_maintenance: 0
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
                status_counts: {
                    waiting: 0,
                    calling: 0,
                    served: 0,
                    returned: 0,
                    cancelled: 0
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
                busy_sizes: []
            }
        },

        buildConicGradient(segments) {
            const list = Array.isArray(segments) ? segments : []
            const total = list.reduce((acc, s) => acc + (Number(s.value) || 0), 0)
            if (total <= 0) {return "conic-gradient(#475569 0% 100%)"}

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

        async fetchStats(selectedPeriod = this.period, { manual = false } = {}) {
            const periodChanged = selectedPeriod !== this.period
            this.period = selectedPeriod
            if (periodChanged) {
                this.currentPage = 1
            }
            this.loading = true
            this.error = ""
            const startedAt = Date.now()
            try {
                const res = await fetch(`/api/stats?period=${encodeURIComponent(this.period)}`)
                if (!res.ok) {
                    this.error = `Не вдалося завантажити статистику (${res.status})`
                    return
                }
                const data = await res.json()
                this.stats = {
                    ...this.stats,
                    ...data,
                    tickets: Array.isArray(data.tickets) ? data.tickets : [],
                    extra: {
                        ...this.stats.extra,
                        ...(data.extra || {}),
                        status_counts: {
                            ...this.stats.extra.status_counts,
                            ...((data.extra && data.extra.status_counts) || {})
                        }
                    }
                }
                if (this.currentPage > this.totalPages) {
                    this.currentPage = this.totalPages
                }
                const now = new Date()
                this.lastUpdatedLabel = now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false })
            } catch (e) {
                console.error("Помилка завантаження статистики:", e)
                this.error = "Помилка мережі при завантаженні статистики"
            } finally {
                if (manual) {
                    const elapsed = Date.now() - startedAt
                    if (elapsed < 250) {
                        await new Promise(resolve => setTimeout(resolve, 250 - elapsed))
                    }
                }
                this.loading = false
            }
        },

        seriesValue(point) {return this.metricMode === "tickets" ? (point.tickets || 0) : (point.guests || 0)},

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
                    isEmpty: true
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
                        isEmpty: false
                    }
                })
        },

        get categorySlices() {return this.buildPieSlices(this.stats.category_breakdown)},

        get durationSlices() {return this.buildPieSlices(this.stats.duration_breakdown)},

        // --- Ticket list filtering & pagination ---
        setTicketFilter(flt) {
            this.ticketStatusFilter = flt
            this.currentPage = 1
        },

        onTicketSearchInput() {
            this.currentPage = 1
        },

        onPageSizeChange() {
            this.currentPage = 1
        },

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
            const size = Number(this.pageSize) || 15
            return Math.max(1, Math.ceil(total / size))
        },

        get paginatedTickets() {
            const size = Number(this.pageSize) || 15
            const page = Math.min(Math.max(1, this.currentPage), this.totalPages)
            const start = (page - 1) * size
            return this.filteredTickets.slice(start, start + size)
        },

        get paginationRangeLabel() {
            const total = this.filteredTickets.length
            if (total === 0) return "0 із 0"
            const size = Number(this.pageSize) || 15
            const page = Math.min(Math.max(1, this.currentPage), this.totalPages)
            const from = (page - 1) * size + 1
            const to = Math.min(total, page * size)
            return `${from}–${to} із ${total}`
        },

        get visiblePages() {
            const total = this.totalPages
            const current = Math.min(Math.max(1, this.currentPage), total)
            if (total <= 7) {
                return Array.from({ length: total }, (_, i) => i + 1)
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

        get wsStatus() {return getWsStatus(this.wsConnected)},

        async init() {
            await this.fetchStats("today")
            this.initWebSocket()
        }
    }
}