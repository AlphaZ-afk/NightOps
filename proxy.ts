import { NextRequest, NextResponse } from 'next/server'

export const config = { matcher: '/api/:path*' }

export function proxy(request: NextRequest) {
  const host = request.headers.get('host')
  const origin = request.headers.get('origin')
  if (!['localhost:3000', '127.0.0.1:3000'].includes(host ?? '') ||
      (request.method !== 'GET' && request.method !== 'HEAD' || origin !== null) &&
      origin !== `http://${host}`) {
    return new NextResponse('Local requests only', { status: 403 })
  }

  const target = new URL('http://127.0.0.1:8472')
  target.pathname = request.nextUrl.pathname
  target.search = request.nextUrl.search
  const headers = new Headers(request.headers)
  // FastAPI checks the origin against the upstream host on every POST.
  if (origin) headers.set('origin', target.origin)
  return NextResponse.rewrite(target, { request: { headers } })
}
