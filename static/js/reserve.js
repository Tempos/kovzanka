const RESERVE_PHONE_DIGITS = 9

function reserveApp(ticketPriceUah = 150) {
    return {
        ...inventoryMixin(),
        ...phoneMaskMixin(false),
        ...skatePickerMixin(),

        ticketPriceUah: Number(ticketPriceUah) || 150,
        durationMinutes: 60,
        availableDurations: [60, 90, 120],
        comment: "",
        submitting: false,
        error: "",
        reservationIdempotencyKey: null,

        get totalUah() {
            const count = this.shoeSizes.length
            const factor = this.durationMinutes / 60
            return Math.round(count * this.ticketPriceUah * factor)
        },

        get canSubmit() { return !this.submitting && this.shoeSizes.length > 0 && this.rawDigits.length >= RESERVE_PHONE_DIGITS },

        async retryInventory() {
            this.inventoryError = false
            await this.fetchInventory()
        },

        async submitReservation() {
            this.error = ""
            if (!this.canSubmit) {
                this.error = "Вкажіть коректний номер телефону та оберіть принаймні одну пару ковзанів."
                return
            }

            if (!this.reservationIdempotencyKey) {
                this.reservationIdempotencyKey =
                    (window.crypto && crypto.randomUUID && crypto.randomUUID()) ||
                    `res_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`
            }

            const origin = window.location.origin
            const returnUrl = `${origin}/status`
            const cancelUrl = `${origin}/reserve`

            this.submitting = true
            try {
                const res = await fetch("/api/public/reserve", {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        "Idempotency-Key": this.reservationIdempotencyKey,
                    },
                    body: JSON.stringify({
                        phone: "+380" + this.rawDigits,
                        shoe_sizes: this.shoeSizes,
                        duration_minutes: this.durationMinutes,
                        comment: this.comment.trim() || null,
                        return_url: returnUrl,
                        cancel_url: cancelUrl,
                        idempotency_key: this.reservationIdempotencyKey,
                    }),
                })

                const data = await res.json().catch(() => ({}))
                if (!res.ok) {
                    if (Array.isArray(data.detail)) {
                        this.error = data.detail.map(e => e.msg || e.loc?.join(".")).join("; ")
                    } else { this.error = data.detail || "Не вдалося створити бронювання. Спробуйте ще раз." }
                    return
                }

                const checkoutUrl = data.checkout_url
                if (!checkoutUrl) {
                    this.error = "Сервер не повернув посилання на оплату Monobank."
                    return
                }

                this.reservationIdempotencyKey = null
                window.location.href = checkoutUrl
            } catch (e) {
                console.error("Помилка бронювання:", e)
                this.error = "Помилка з'єднання. Спробуйте ще раз."
            } finally {this.submitting = false}
        },

        init() {this.initInventory()},
    }
}