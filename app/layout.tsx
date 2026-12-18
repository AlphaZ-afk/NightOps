import './style.css'
import './landing.css'
import './workspace.css'
import {GeistSans} from 'geist/font/sans'
export const metadata={title:'NightOps · Autonomous Engineering'}
export default function Layout({children}:{children:React.ReactNode}){return <html lang="en"><body className={GeistSans.className}>{children}</body></html>}
