function statsApp() {
    return {
        ...wsSyncMixin(),

        period: "today",
        metricMode: "guests", // "guests" | "tickets"
        loading: false,
        lastUpdatedLabel: "",
        error: "",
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
            this.period = selectedPeriod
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
                    extra: {
                        ...this.stats.extra,
                        ...(data.extra || {}),
                        status_counts: {
                            ...this.stats.extra.status_counts,
                            ...((data.extra && data.extra.status_counts) || {})
                        }
                    }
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

        get wsStatus() {return getWsStatus(this.wsConnected)},

        async init() {
            await this.fetchStats("today")
            this.initWebSocket()
        }
    }
}