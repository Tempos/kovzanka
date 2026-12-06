function displayApp() {
    const STORAGE_KEY = "ak_display_dynamic_blocks"
    let initialDynamic = false
    try {
        const saved = localStorage.getItem(STORAGE_KEY)
        if (saved !== null) initialDynamic = saved === "true"
    } catch (e) {}

    return {
        ...queueMixin(),
        ...wsSyncMixin(),

        // --- STATE AND VARIABLES ---
        dynamicBlocks: initialDynamic,
        hideCalling: false,
        hideWaiting: false,
        hideOnIce: false,
        isFullscreen: false,
        now: Date.now(),
        showQr: false,
        _prevFloatingQrNeeded: null,

        get autoHideEmpty() { return this.dynamicBlocks },

        // --- COMPUTED PROPERTIES ---
        get callingItems() { return this.queue.filter(item => item.status === "ВИКЛИКАЄТЬСЯ") },
        get waitingItems() { return this.queue.filter(item => item.status === "ЧЕКАЄ") },
        get servedItems() { return this.queue.filter(item => item.status === "ОБСЛУГОВУЄТЬСЯ") },
        get wsStatus() { return getWsStatus(this.wsConnected) },

        get maxTopRows() {
            const prop = this.isFullscreen ? "--fs-top-rows" : "--top-rows"
            const raw = getComputedStyle(document.body).getPropertyValue(prop).trim()
            const parsed = parseInt(raw, 10)
            return Number.isFinite(parsed) && parsed > 0 ? parsed : 4
        },

        get callingRowsCount() {
            if (!this.showCalling || this.callingItems.length === 0) return 0
            const tilesEl = document.querySelector('.top-sections-wrapper > div[x-show="showCalling"] .ak-tiles')
            if (!tilesEl) return 0
            const tiles = Array.from(tilesEl.children).filter(el => el.getBoundingClientRect().height > 0)
            if (tiles.length === 0) return 0
            const rowTops = new Set(tiles.map(el => Math.round(el.getBoundingClientRect().top)))
            return rowTops.size
        },

        get hasEmbeddedQr() {
            if (!this.showCalling) return false
            if (!this.dynamicBlocks && this.callingItems.length === 0) {return this.maxTopRows > 0}
            if (this.callingItems.length === 0) return false
            return this.callingRowsCount < this.maxTopRows
        },

        get showCalling() {
            if (this.hideCalling) return false
            if (!this.dynamicBlocks) return true
            if (this.queueLoadError && this.callingItems.length === 0) return true
            return !(this.autoHideEmpty && this.callingItems.length === 0)
        },
        get showWaiting() {
            if (this.hideWaiting) return false
            if (!this.dynamicBlocks) return true
            if (this.queueLoadError && this.waitingItems.length === 0) return true
            return !(this.autoHideEmpty && this.waitingItems.length === 0)
        },
        get showOnIce() {
            if (this.hideOnIce) return false
            if (!this.dynamicBlocks) return true
            if (this.queueLoadError && this.servedItems.length === 0) return true
            return !(this.autoHideEmpty && this.servedItems.length === 0)
        },

        get topIsFull() {
            if (!this.dynamicBlocks) return false
            const isFhd = window.innerWidth >= 1536 && window.innerHeight >= 750
            const callingCols = isFhd ? 4 : 5
            const waitingCols = isFhd ? 8 : 10
            const callingRows = this.showCalling ? Math.ceil(this.callingItems.length / callingCols) : 0
            const waitingRows = this.showWaiting ? Math.ceil(this.waitingItems.length / waitingCols) : 0
            return Math.max(callingRows, waitingRows) >= 4
        },

        toggleDynamicBlocks() {
            try {
                const saved = localStorage.getItem(STORAGE_KEY)
                if (saved !== null) this.dynamicBlocks = saved === "true"
            } catch (e) {}
            this.dynamicBlocks = !this.dynamicBlocks
            try {
                localStorage.setItem(STORAGE_KEY, String(this.dynamicBlocks))
            } catch (e) {}
            this.syncFloatingQr()
        },

        syncFloatingQr() {
            requestAnimationFrame(() => {
                if (!this.dynamicBlocks) {
                    const needsFloatingQr = !this.hasEmbeddedQr
                    if (needsFloatingQr !== this._prevFloatingQrNeeded) {
                        this.showQr = needsFloatingQr
                        this._prevFloatingQrNeeded = needsFloatingQr
                    }
                    return
                }
                const isCallingEmpty = this.callingItems.length === 0
                const needsFloatingQr = isCallingEmpty || !this.hasEmbeddedQr

                if (needsFloatingQr !== this._prevFloatingQrNeeded) {
                    this.showQr = needsFloatingQr
                    this._prevFloatingQrNeeded = needsFloatingQr
                }
            })
        },

        // --- FULLSCREEN MODE ---
        syncFullscreenClass() {
            const isBrowserF11 =
                (window.innerWidth >= window.screen.width - 2 && window.innerHeight >= window.screen.height - 2) ||
                window.matchMedia("(display-mode: fullscreen)").matches
            const active = Boolean(document.fullscreenElement) || isBrowserF11
            this.isFullscreen = active
            document.body.classList.toggle("fullscreen-mode", active)
        },
        toggleFullScreen() {
            if (!document.fullscreenElement) {
                document.documentElement.requestFullscreen().catch(err => { console.error("Error attempting to enable full-screen mode:", err) })
            } else if (document.exitFullscreen) { document.exitFullscreen() }
        },
        getItemPeopleCount(item) {
            if (!item) return 1
            const sizes = item.shoe_sizes
            if (Array.isArray(sizes) && sizes.length > 0) { return sizes.length }
            if (typeof sizes === "string" && sizes.trim() !== "") {
                const parts = sizes.split(",").map(s => s.trim()).filter(Boolean)
                if (parts.length > 0) return parts.length
            }
            if (typeof item.people_count === "number" && !Number.isNaN(item.people_count)) { return Math.max(0, item.people_count) }
            if (typeof item.guests_count === "number" && !Number.isNaN(item.guests_count)) { return Math.max(0, item.guests_count) }
            return 1
        },
        sumPeople(items) {
            if (!Array.isArray(items)) return 0
            return items.reduce((sum, item) => sum + this.getItemPeopleCount(item), 0)
        },
        get callingPeopleCount() { return this.sumPeople(this.callingItems) },
        get waitingPeopleCount() { return this.sumPeople(this.waitingItems) },
        get servedPeopleCount() { return this.sumPeople(this.servedItems) },
        get totalPeopleCount() { return this.callingPeopleCount + this.waitingPeopleCount + this.servedPeopleCount },
        get totalTicketsCount() { return this.callingItems.length + this.waitingItems.length + this.servedItems.length },

        // --- LIFECYCLE ---
        init() {
            window.addEventListener("storage", (event) => {
                if (event.key !== STORAGE_KEY || event.newValue === null) return
                this.dynamicBlocks = event.newValue === "true"
                this.syncFloatingQr()
            })

            const origFetchQueue = this.fetchQueue.bind(this)
            this.fetchQueue = async () => {
                await origFetchQueue()
                this.syncFloatingQr()
            }

            this.fetchQueue()
            setInterval(() => { this.now = Date.now() }, 1000)
            this.initWebSocket()

            this.syncFullscreenClass()
            document.addEventListener("fullscreenchange", () => {
                this.syncFullscreenClass()
                this.syncFloatingQr()
            })
            window.addEventListener("resize", () => {
                this.syncFullscreenClass()
                this.syncFloatingQr()
            })
        },
    }
}