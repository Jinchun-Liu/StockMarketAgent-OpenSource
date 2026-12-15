import { HomeClient, Workbench } from "@/app/connected";

export default function Home() {
  return process.env.NEXT_PUBLIC_RUNTIME_MODE === "PUBLIC_STATIC" ||
    process.env.NEXT_PUBLIC_RUNTIME_MODE === "R2_PRIVATE_PREVIEW"
    ? <HomeClient /> : <Workbench />;
}
