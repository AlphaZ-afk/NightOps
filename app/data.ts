export const repos=['atlas-api','web-console','billing-service','auth-core','data-pipeline','edge-router']
export const languages=['TypeScript','TypeScript','Go','Python','Python','Go']
export const agents=['Scanner','Planner','Developer','QA','Security','Reviewer']
export const roles=['Maps dependencies and detects code smells','Ranks work by risk and impact','Prepares focused patches','Checks regression suites','Audits dependency and access risks','Reviews changes independently']
export const jobs=['Scanning dependencies','Ranking backlog','Fixing retry logic','Testing checkout','Auditing sessions','Reviewing PR #284']
export const events=['discovered 4 dependency issues','prioritized 2 high-impact tasks','started fixing retry logic','started 48 regression tests','completed the session audit','approved changes in PR #284']
export const states=['Review','Testing','In Progress','Needs Attention','Discovered','Planned','Completed','Review']
export const titles=['Limit retries on upstream timeout','Prevent duplicate checkout','Handle missing invoice IDs','Reject expired sessions','Update parser dependency','Bound request queue','Cache health responses','Trim search input']
export const changes=[['Retries continue indefinitely','Cap attempts at three','while (failed)','while (failed && attempts++ < 3)'],['Double clicks repeat orders','Lock while pending','submit()','if (!pending) submit()'],['Missing IDs reach storage','Skip blank IDs','store(id)','if id != "" { store(id) }'],['Stale tokens accepted','Compare expiry to clock','return valid','return valid and exp > now'],['Parser is outdated','Upgrade parser','parser==2','parser==3'],['Queue grows without limit','Set capacity','make(chan Job)','make(chan Job, 64)'],['Repeated probes hit storage','Cache probes','probe()','cachedProbe()'],['Spaces distort matches','Normalize queries','find(q)','find(q.trim())']]
export const checks=['Verified','Checks running','Checks running','Needs attention','Verified']
export const prs=[0,7,1,3,6]
export const integrations=['GitHub','SonarQube Cloud','Omega','Tirion']
export const settings=['Agent write permissions','Repository access','Protect main branch','Require human approval','Review notifications','Scheduled shifts']
export const trend=[72,77,75,81,79,86,84,88,89,87,92,94].map((quality,i)=>({week:'W'+(i+1),quality,coverage:quality-6+i%3}))
export const scores=[96,92,88,80,94,90]
export const runs=[0,1,3,2,5,4]

export const fixtures=[
 ['src/client.ts','client.test.ts','The offline endpoint receives a fourth request after three timeouts.',48,12842],
 ['src/checkout.tsx','checkout.test.tsx','Two clicks produce two payment requests while the first is pending.',62,8240],
 ['invoice.go','invoice_test.go','An empty identifier reaches the storage layer.',39,6103],
 ['session.py','test_session.py','The expiry check is skipped for an otherwise valid token.',71,5027],
 ['requirements.txt','test_parser.py','The parser fixture expects version three but the manifest pins version two.',33,13810],
 ['queue.go','queue_test.go','The producer blocks before the consumer starts.',25,4210]
] as const
