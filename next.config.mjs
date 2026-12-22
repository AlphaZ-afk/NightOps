import { PHASE_DEVELOPMENT_SERVER } from 'next/constants.js'

// Keep the static export for NightShift.cmd. Development uses the API proxy.
export default phase => ({
  devIndicators: false,
  ...(phase === PHASE_DEVELOPMENT_SERVER ? {} : { output: 'export' }),
})
