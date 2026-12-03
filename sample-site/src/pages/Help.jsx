import { useState } from 'react'

// KNOWN ISSUE: the answer panels only render after a question is opened, and one of them
// contains an image without alt text, so it is only found after interaction.
const faqs = [
  { q: 'How long does shipping take?', a: 'Orders ship within 2 working days and arrive in 3 to 5.' },
  { q: 'What sizes do you stock?', a: 'See the chart below.', img: '/img/size-chart.svg' },
  { q: 'Can I return a gift?', a: 'Yes, within 30 days, with the gift receipt.' },
]

export default function Help() {
  const [open, setOpen] = useState(null)
  return (
    <>
      <h1>Help centre</h1>
      {faqs.map((f, i) => (
        <div className="faq-item" key={f.q}>
          <button className="faq-q" aria-expanded={open === i} onClick={() => setOpen(open === i ? null : i)}>
            {f.q}
          </button>
          {open === i && (
            <div>
              <p className="muted">{f.a}</p>
              {f.img && <img src={f.img} />}
            </div>
          )}
        </div>
      ))}
    </>
  )
}
