// KNOWN ISSUES: unlabeled inputs, checkbox without a label, low-contrast helper text.
export default function Account() {
  return (
    <>
      <h1>Sign in</h1>
      <form className="form" onSubmit={(e) => e.preventDefault()}>
        <input type="email" placeholder="Email" />
        <input type="password" placeholder="Password" />
        <div><input type="checkbox" /> <span className="muted">Keep me signed in</span></div>
        <button className="btn" type="submit">Sign in</button>
        <p className="muted">Forgot your password? Contact support.</p>
      </form>
    </>
  )
}
