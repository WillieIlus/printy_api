export function useCurrency() {
  const formatter = new Intl.NumberFormat('en-KE', {
    style: 'currency',
    currency: 'KES',
    maximumFractionDigits: 0,
  })
  return { formatKes: (amount?: number | null) => amount === undefined || amount === null ? 'To be confirmed' : formatter.format(amount) }
}
