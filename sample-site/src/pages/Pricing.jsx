// KNOWN ISSUES: plan names use the muted token; the "Join" buttons use the low-contrast brand colour.
export default function Pricing() {
  const plans = [
    ['Free', '$0', 'Standard shipping'],
    ['Plus', '$5/mo', 'Free shipping, early access'],
    ['Studio', '$12/mo', 'Everything in Plus, studio events'],
  ]
  return (
    <>
      <h1>Membership</h1>
      <table>
        <tbody>
          {plans.map(([name, price, perks]) => (
            <tr key={name}>
              <td className="muted">{name}</td>
              <td>{price}</td>
              <td>{perks}</td>
              <td><button className="btn">Join</button></td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  )
}
