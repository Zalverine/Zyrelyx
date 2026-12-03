// KNOWN ISSUES: inputs rely on placeholders instead of labels; submit uses low-contrast brand colour.
export default function Contact() {
  return (
    <>
      <h1>Contact us</h1>
      <p className="muted">We reply within two working days.</p>
      <form className="form" onSubmit={(e) => e.preventDefault()}>
        <input type="text" placeholder="Your name" />
        <input type="email" placeholder="Email" />
        <select>
          <option>Order question</option>
          <option>Returns</option>
          <option>Something else</option>
        </select>
        <textarea rows="4" placeholder="Message" />
        <button className="btn" type="submit">Send</button>
      </form>
    </>
  )
}
